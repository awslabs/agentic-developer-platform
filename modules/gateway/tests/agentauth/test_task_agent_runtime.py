"""Real delivery factories select the installed protected or standalone worker."""

# ruff: noqa: F811
import json
import socket

import boto3
import httpx
import pytest
from fastapi import HTTPException

from src.agentauth import task_agent_runtime as factory
from src.agentauth import workload
from src.agentauth.routes import get_agent_runtime
from src.agentauth.task_routes import task_delivery
from src.agentauth.task_runtime_routes import task_runtime
from src.agentauth.workload import WorkloadRefusedError
from tests.agentauth.test_bootstrap_routes import DIGEST, kubernetes, provision, store  # noqa: F401


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("Unexpected network call"))


@pytest.fixture
def configured(monkeypatch, store, kubernetes):
    verifier, state, token_path, seen = kubernetes
    factory.get_task_agent_runtime.cache_clear()
    get_agent_runtime.cache_clear()
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    monkeypatch.setenv("ADP_TASK_API_WORKER_ENABLED", "true")
    monkeypatch.setenv("AGENT_AUTHORITY_TABLE", store.table)
    monkeypatch.setenv("WEBHOOK_EVENTS_TABLE", "tasks")
    monkeypatch.setenv("AGENT_RUN_CREDENTIAL_KEY", "task-test-key")
    monkeypatch.setenv("ADP_TASK_WORKER_IMAGE_DIGESTS", DIGEST)
    monkeypatch.setenv("AGENT_WORKER_IMAGE_DIGESTS", "sha256:" + "b" * 64)
    monkeypatch.setenv("AGENT_WORKER_SERVICE_ACCOUNT", "generic-must-not-be-used")
    monkeypatch.setattr(factory.boto3, "client", lambda *args, **kwargs: store.client)
    monkeypatch.setattr(workload.ssl, "create_default_context", lambda **kwargs: object())
    monkeypatch.setattr(workload.httpx, "Client", lambda **kwargs: verifier._client)
    state["spec"] = {
        "containers": [
            {
                "name": "agent-worker",
                "env": [{"name": "ADP_TASK_API_WORKER_ENABLED", "value": "true"}, {"name": "ADP_AGENT_AUTHORITY_ENABLED", "value": "false"}],
            }
        ]
    }
    runtime = factory.get_task_agent_runtime()
    runtime.workloads._gateway_token_path = token_path
    yield runtime, state
    factory.get_task_agent_runtime.cache_clear()
    get_agent_runtime.cache_clear()


def test_task_factory_works_while_generic_authority_stays_disabled(configured):
    runtime, state = configured
    assert runtime.workloads.verify("pod-token").service_account == "agent-scaledjob-sa"
    with pytest.raises(HTTPException) as refused:
        get_agent_runtime()
    assert refused.value.status_code == 503
    state["spec"]["containers"][0]["env"] = [{"name": "ADP_AGENT_AUTHORITY_ENABLED", "value": "true"}]
    with pytest.raises(WorkloadRefusedError):
        runtime.workloads.verify("pod-token")


def test_task_verifier_rejects_generic_or_unapproved_image(configured):
    runtime, state = configured
    state["digest"] = "sha256:" + "b" * 64
    with pytest.raises(WorkloadRefusedError):
        runtime.workloads.verify("pod-token")


def test_factory_after_task_flag_disable_supports_only_stop_route(configured, monkeypatch):
    runtime, _ = configured
    monkeypatch.setenv("ADP_TASK_API_WORKER_ENABLED", "false")
    assert factory.get_task_agent_runtime() is runtime
    assert runtime.workloads.verify("pod-token").uid == "pod-a"
    with pytest.raises(HTTPException):
        task_runtime(runtime)
    assert task_runtime(runtime, stop_only=True).repository


def test_task_image_allowlist_does_not_fallback_to_generic(configured, monkeypatch):
    monkeypatch.delenv("ADP_TASK_WORKER_IMAGE_DIGESTS")
    factory.get_task_agent_runtime.cache_clear()
    with pytest.raises(HTTPException) as refused:
        factory.get_task_agent_runtime()
    assert refused.value.status_code == 503


@pytest.fixture
def protected(monkeypatch, store, kubernetes):
    verifier, state, token_path, seen = kubernetes
    factory.get_task_agent_runtime.cache_clear()
    get_agent_runtime.cache_clear()
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "true")
    monkeypatch.setenv("AGENT_AUTHORITY_TABLE", store.table)
    monkeypatch.setenv("AGENT_RUN_CREDENTIAL_KEY", "test-only-protected-key")
    monkeypatch.setenv("AGENT_WORKER_IMAGE_DIGESTS", DIGEST)
    monkeypatch.setenv("ADP_RUN_TASKS_ENABLED", "true")
    for name in ("AGENT_WORKER_SERVICE_ACCOUNT", "ADP_TASK_API_WORKER_ENABLED", "ADP_TASK_WORKER_IMAGE_DIGESTS", "ADP_TASK_API_QUEUE_URL"):
        monkeypatch.delenv(name, raising=False)
    sqs = boto3.client("sqs", region_name="us-east-1")
    queue = sqs.create_queue(QueueName="protected-default-worker")["QueueUrl"]
    monkeypatch.setenv("ADP_RUN_TASK_QUEUE_URL", queue)
    envelope, _ = provision(store)
    sqs.send_message(QueueUrl=queue, MessageBody=json.dumps(envelope))
    monkeypatch.setattr(factory.boto3, "client", lambda name, **kwargs: {"dynamodb": store.client, "sqs": sqs}[name])

    # Retain the existing API fixture's token, Pod UID, audience and immutable
    # image checks while modelling the deployed protected service account.
    state["spec"] = {
        "serviceAccountName": "agent-authority-worker-sa",
        "containers": [{"name": "agent-worker", "env": [{"name": "ADP_AGENT_AUTHORITY_ENABLED", "value": "true"}]}],
    }
    original_transport = verifier._client._transport

    def transport(request):
        response = original_transport.handle_request(request)
        if request.method == "POST":
            data = response.json()
            data["status"]["authenticated"] = state.get("authenticated", True)
            data["status"]["user"]["username"] = state.get("username", "system:serviceaccount:adp-agents:agent-authority-worker-sa")
            return httpx.Response(response.status_code, json=data)
        return response

    client = httpx.Client(base_url="https://kubernetes.test", transport=httpx.MockTransport(transport))
    monkeypatch.setattr(workload.ssl, "create_default_context", lambda **kwargs: object())
    monkeypatch.setattr(workload.httpx, "Client", lambda **kwargs: client)
    runtime = factory.get_task_agent_runtime()
    runtime.workloads._gateway_token_path = token_path
    yield runtime, state, envelope, seen
    client.close()
    factory.get_task_agent_runtime.cache_clear()
    get_agent_runtime.cache_clear()


def test_default_protected_worker_receives_assignment_without_optional_task_api_flag(protected):
    runtime, state, envelope, seen = protected
    assert runtime is get_agent_runtime()
    assert state["spec"]["containers"][0]["env"] == [{"name": "ADP_AGENT_AUTHORITY_ENABLED", "value": "true"}]
    pod = runtime.workloads.verify("pod-token")
    assert pod.service_account == "agent-authority-worker-sa"
    delivery = task_delivery(runtime)
    assert delivery.allow_task_api is False and delivery.allow_legacy is True
    assert json.loads(delivery.acquire(pod.uid)) == envelope
    assert delivery.read(pod.uid)["invocation_id"] == "run-a"
    assert any(request.url.path.endswith("/tokenreviews") for request in seen)


@pytest.mark.parametrize("invalid", ["token", "token_service_account", "pod_service_account", "image", "audience", "uid"])
def test_default_delivery_still_requires_real_matching_workload(protected, invalid):
    runtime, state, _, _ = protected
    if invalid == "token":
        state["authenticated"] = False
    elif invalid == "token_service_account":
        state["username"] = "system:serviceaccount:adp-agents:other-worker"
    elif invalid == "pod_service_account":
        state["spec"]["serviceAccountName"] = "other-worker"
    elif invalid == "image":
        state["digest"] = "sha256:" + "b" * 64
    elif invalid == "audience":
        state["audiences"] = ["unrelated-service"]
    else:
        state["token_uid"] = "replaced-pod"
    with pytest.raises(WorkloadRefusedError):
        runtime.workloads.verify("pod-token")
    assert runtime.store._read("PODTASK#pod-a", "DELIVERY") is None


def test_combined_mode_keeps_protected_verification_and_optional_delivery(protected, monkeypatch):
    runtime, state, envelope, _ = protected
    monkeypatch.setenv("ADP_TASK_API_WORKER_ENABLED", "true")
    state["spec"]["containers"][0]["env"].append({"name": "ADP_TASK_API_WORKER_ENABLED", "value": "true"})
    factory.get_task_agent_runtime.cache_clear()
    assert factory.get_task_agent_runtime() is runtime
    assert runtime.workloads.verify("pod-token").service_account == "agent-authority-worker-sa"
    delivery = task_delivery(runtime)
    assert delivery.allow_task_api is True and delivery.allow_legacy is True
    assert json.loads(delivery.acquire("pod-a")) == envelope


def test_protected_factory_never_falls_back_to_optional_task_image_allowlist(protected, monkeypatch):
    monkeypatch.delenv("AGENT_WORKER_IMAGE_DIGESTS")
    monkeypatch.setenv("ADP_TASK_WORKER_IMAGE_DIGESTS", DIGEST)
    monkeypatch.setenv("ADP_TASK_API_WORKER_ENABLED", "true")
    factory.get_task_agent_runtime.cache_clear()
    get_agent_runtime.cache_clear()
    with pytest.raises(HTTPException) as refused:
        factory.get_task_agent_runtime()
    assert refused.value.status_code == 503
