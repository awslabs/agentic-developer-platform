"""Cancel real bound startup failures without weakening pending/live boundaries."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from botocore.exceptions import EndpointConnectionError

from src.activity.control_service import ControlError
from src.agentauth.bootstrap import BootstrapRefusedError, envelope_digest
from src.agentauth.execution import ExecutionStateError, evaluate_execution_state
from src.agentauth.gitlab_pending_cancellation import GitlabExitedCancellation
from src.agentauth.routes import AgentRuntime
from src.agentauth.store import AuthorityStoreError, EpochRotationConflictError
from src.agentauth.workload import WORKLOAD_HEADER, KubernetesWorkloadVerifier, RetainedWorkerExitObserver, WorkloadRefusedError
from tests.agentauth.test_bootstrap_routes import DIGEST, http_client
from tests.agentauth.test_bootstrap_routes import kubernetes as kubernetes_fixture
from tests.agentauth.test_gitlab_pending_cancellation import BODY, PATH, POD
from tests.agentauth.test_gitlab_pending_cancellation import owner_http as owner_http_fixture
from tests.agentauth.test_gitlab_pending_cancellation import pending as pending_fixture
from tests.agentauth.test_gitlab_pending_cancellation import store as store_fixture

store = store_fixture
pending = pending_fixture
owner_http = owner_http_fixture
kubernetes = kubernetes_fixture


@pytest.fixture
def exited(pending, tmp_path):
    token = tmp_path / "gateway-token"
    token.write_text("offline-kubernetes-token")
    state = {
        "status_code": 200,
        "pod": {
            "metadata": {"name": POD.name, "namespace": POD.namespace, "uid": POD.uid},
            "spec": {"serviceAccountName": POD.service_account, "restartPolicy": "Never"},
            "status": {
                "phase": "Failed",
                "containerStatuses": [{"name": "agent-worker", "imageID": "registry/image@" + DIGEST, "state": {"terminated": {"exitCode": 1}}}],
            },
        },
    }
    requests = []

    def request(req):
        assert req.method == "GET" and req.url.path == "/api/v1/namespaces/adp-agents/pods/worker"
        requests.append(req.url.path)
        return httpx.Response(state["status_code"], json=state["pod"])

    with httpx.Client(base_url="https://kubernetes.test", transport=httpx.MockTransport(request)) as client:
        workloads = RetainedWorkerExitObserver(client=client, namespace=POD.namespace, service_account=POD.service_account, gateway_token_path=token)
        service = GitlabExitedCancellation(pending.store, "events-test", workloads)
        yield SimpleNamespace(service=service, state=state, requests=requests, workloads=workloads)


def bind(pending):
    return pending.store.bind(invocation_id="native-run", digest=envelope_digest(pending.envelope), pod=POD, now=datetime.now(UTC))


def stop(exited, *, before=lambda: None, body=None):
    return exited.service.cancel(exited.service.capture("tenant", "native-run", "human"), body or BODY, before_commit=before)


def test_bound_root_exit_preserves_history_and_fences_old_credentials(pending, exited):
    bind(pending)
    before = exited.service.capture("tenant", "native-run", "human")
    with pytest.raises(BootstrapRefusedError):
        pending.capture()  # The original pending-only service never adopts bound runs.
    receipt = stop(exited)
    after = exited.service.capture("tenant", "native-run", "human")
    assert receipt["status"] == "cancelled_after_workload_exit_before_registration"
    assert receipt["runtime_authority_issued"] is None and receipt["workload_exit_verified"] is True
    assert receipt["queue_settled"] is False and receipt["workload_absence_verified"] is False
    assert after["execution"]["status"] == {"S": "cancelled"}
    assert after["event"]["status"] == {"S": "aborted"}
    assert after["event"]["completed_at"] == after["event"]["status_updated_at"] == {"S": receipt["completed_at"]}
    for field in ("grant", "authority", "dispatch", "pod_binding"):
        assert before[field] == after[field]
    for field in ("workload_binding", "pod_name", "pod_ip", "current_attempt", "current_credential_epoch", "min_acceptable_credential_epoch"):
        assert before["execution"][field] == after["execution"][field]
    with pytest.raises(BootstrapRefusedError):
        bind(pending)
    record = pending.store.authority.load_execution(invocation_id="native-run", tenant_id="tenant")
    with pytest.raises(ExecutionStateError, match="execution_not_active"):
        evaluate_execution_state(
            record=record,
            invocation_id="native-run",
            attempt=1,
            tenant_id="tenant",
            credential_epoch=1,
            now=datetime.now(UTC),
            presented_workload_binding=POD.uid,
        )
    with pytest.raises(EpochRotationConflictError):
        pending.store.authority.rotate_credential_epoch(
            invocation_id="native-run", tenant_id="tenant", expected_epoch=1, expected_attempt=1, workload_binding=POD.uid, overlap_seconds=0
        )


@pytest.mark.parametrize("change", ["running", "missing", "replacement", "wrong_service_account", "no_termination", "timeout_status"])
def test_actual_kubernetes_exit_checks_reject_weak_evidence(pending, exited, change):
    bind(pending)
    if change == "running":
        exited.state["pod"]["status"]["phase"] = "Running"
    elif change == "missing":
        exited.state["status_code"] = 404
    elif change == "replacement":
        exited.state["pod"]["metadata"]["uid"] = "replacement-pod"
    elif change == "wrong_service_account":
        exited.state["pod"]["spec"]["serviceAccountName"] = "unrelated"
    elif change == "no_termination":
        exited.state["pod"]["status"]["containerStatuses"][0]["state"] = {"running": {}}
    else:
        exited.state["status_code"] = 503
    with pytest.raises(BootstrapRefusedError):
        stop(exited)
    assert pending.store._read("TENANT#tenant", "EXEC#native-run")["status"] == {"S": "active"}


def test_exit_rechecked_at_commit_and_registration_race_rolls_back(pending, exited):
    bind(pending)
    before = exited.service.capture("tenant", "native-run", "human")

    def changed_exit():
        exited.state["pod"]["metadata"]["uid"] = "replacement"

    with pytest.raises(BootstrapRefusedError):
        exited.service.cancel(before, BODY, before_commit=changed_exit)
    exited.state["pod"]["metadata"]["uid"] = POD.uid

    def registered():
        pending.store.client.put_item(TableName=pending.store.table, Item={"pk": {"S": "TENANT#tenant"}, "sk": {"S": "REG#native-run#1"}})

    with pytest.raises(BootstrapRefusedError):
        stop(exited, before=registered)
    execution = pending.store._read("TENANT#tenant", "EXEC#native-run")
    assert execution["status"] == {"S": "active"} and "abort_command_id" not in execution
    event = pending.store.client.get_item(TableName="events-test", Key={k: before["event"][k] for k in ("event_id", "arrived_at")})["Item"]
    assert event == before["event"]


def test_ambiguous_commit_and_exact_replay_survive_pod_cleanup(pending, exited, monkeypatch):
    bind(pending)
    original = pending.store.client.transact_write_items

    def ambiguous(**kwargs):
        original(**kwargs)
        raise EndpointConnectionError(endpoint_url="https://dynamodb.example.test")

    monkeypatch.setattr(pending.store.client, "transact_write_items", ambiguous)
    first = stop(exited)
    reads = len(exited.requests)
    exited.state["status_code"] = 404
    assert stop(exited) == first and len(exited.requests) == reads
    with pytest.raises(BootstrapRefusedError):
        stop(exited, body={**BODY, "command_id": "11db7198-b77c-4a69-9d81-2d59e6f26b62"})
    with pytest.raises(BootstrapRefusedError):
        stop(exited, body={**BODY, "reason": "Changed reason"})


@pytest.mark.parametrize("field", ["grant", "authority", "dispatch", "pod_binding"])
def test_each_protected_binding_race_rolls_back(pending, exited, field):
    bind(pending)
    capture = exited.service.capture("tenant", "native-run", "human")

    def race():
        row = deepcopy(capture[field])
        row["changed_after_capture"] = {"S": "changed"}
        # Change an existing protected attribute too, so conditional equality
        # detects it rather than relying on an unknown future attribute name.
        key = "tenant_id" if "tenant_id" in row else "human_id"
        row[key] = {"S": "other"}
        pending.store.client.put_item(TableName=pending.store.table, Item=row)

    with pytest.raises((BootstrapRefusedError, AuthorityStoreError, ControlError)):
        exited.service.cancel(capture, BODY, before_commit=race)
    assert pending.store._read("TENANT#tenant", "EXEC#native-run")["status"] == {"S": "active"}


def test_real_credential_rotation_wins_against_stale_cancellation_capture(pending, exited):
    bind(pending)
    captured = exited.service.capture("tenant", "native-run", "human")

    def rotate():
        assert (
            pending.store.authority.rotate_credential_epoch(
                invocation_id="native-run", tenant_id="tenant", expected_epoch=1, expected_attempt=1, workload_binding=POD.uid, overlap_seconds=0
            )
            == 2
        )

    with pytest.raises(BootstrapRefusedError):
        exited.service.cancel(captured, BODY, before_commit=rotate)
    row = pending.store._read("TENANT#tenant", "EXEC#native-run")
    assert row["status"] == {"S": "active"} and row["current_credential_epoch"] == {"N": "2"}
    assert "abort_command_id" not in row


async def test_ordinary_owner_http_cancel_readback_and_nonowner_refusal(owner_http, pending, exited, monkeypatch):
    bind(pending)
    monkeypatch.setattr("src.agentauth.gitlab_pending_cancellation.exited_cancellation_service", lambda service: exited.service)
    owner_http.user.user_id = "sub-other"
    assert (await owner_http.client.post(PATH, json=BODY)).status_code == 404
    owner_http.user.user_id = "sub-human"
    monkeypatch.setenv("FEATURE_AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    first = await owner_http.client.post(PATH, json=BODY)
    assert first.status_code == 200, first.text
    assert first.json()["state"] == "terminal" and first.json()["command_status"] == "applied"
    # After a durable cancellation, readback must not initialize Kubernetes at
    # all: configuration and the retained Pod may already have been cleaned up.
    from src.agentauth.gitlab_pending_cancellation import GitlabExitedCancellation

    monkeypatch.setattr(
        "src.agentauth.gitlab_pending_cancellation.exited_cancellation_service",
        lambda service: GitlabExitedCancellation(service.store, service.events_table),
    )

    def unavailable():
        raise AssertionError("durable receipt must not initialize the live verifier")

    monkeypatch.setattr("src.agentauth.gitlab_pending_cancellation.exited_workload_verifier", unavailable)
    assert (await owner_http.client.post(PATH, json=BODY)).json() == first.json()
    path = PATH.removesuffix("abort") + "cancellation/" + BODY["command_id"]
    assert (await owner_http.client.get(path)).json() == first.json()["cancellation"]
    owner_http.user.org_id = "foreign"
    assert (await owner_http.client.get(path)).status_code == 404


@pytest.mark.parametrize("explicit_identity", [True, False])
def test_real_in_cluster_exit_observer_needs_no_admission_digest_or_activation(pending, exited, monkeypatch, tmp_path, explicit_identity):
    import ssl
    from pathlib import Path

    from src.agentauth import workload

    monkeypatch.setenv("FEATURE_AGENT_CONTROL_ENABLED", "false")
    monkeypatch.setenv("AGENT_AUTHORITY_ENABLED", "false")
    monkeypatch.setenv("AGENT_WORKER_IMAGE_DIGESTS", "")
    service_account = POD.service_account if explicit_identity else "agent-authority-worker-sa"
    if explicit_identity:
        monkeypatch.setenv("AGENT_WORKER_NAMESPACE", POD.namespace)
        monkeypatch.setenv("AGENT_WORKER_SERVICE_ACCOUNT", service_account)
    else:
        monkeypatch.delenv("AGENT_WORKER_NAMESPACE", raising=False)
        monkeypatch.delenv("AGENT_WORKER_SERVICE_ACCOUNT", raising=False)
    exited.state["pod"]["spec"]["serviceAccountName"] = service_account
    (tmp_path / "ca.crt").write_bytes(Path(ssl.get_default_verify_paths().cafile).read_bytes())
    (tmp_path / "token").write_text("offline-gateway-token")
    monkeypatch.setattr(workload, "_SA_DIRECTORY", tmp_path)
    client = exited.workloads._client

    def fixed_client(**kwargs):
        assert kwargs["base_url"] == "https://kubernetes.default.svc"
        assert isinstance(kwargs["verify"], ssl.SSLContext)
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False and kwargs["timeout"] == 5.0
        return client

    monkeypatch.setattr(workload.httpx, "Client", fixed_client)
    verifier = RetainedWorkerExitObserver.in_cluster()
    assert not hasattr(verifier, "verify") and not hasattr(verifier, "verify_bound")
    with pytest.raises(WorkloadRefusedError):
        KubernetesWorkloadVerifier.in_cluster()
    assert verifier._namespace == POD.namespace and verifier._service_account == service_account
    bind(pending)
    service = GitlabExitedCancellation(pending.store, "events-test", verifier)
    assert service.capture("tenant", "native-run", "human")["receipt"] is None


def test_real_bootstrap_refusal_then_exact_exited_pod_cancellation(pending, kubernetes, monkeypatch, tmp_path):
    client, _ = http_client(pending.store, kubernetes, monkeypatch, posture="enforcing")
    monkeypatch.setattr(AgentRuntime, "validate_flow", AsyncMock())
    monkeypatch.setattr(
        "src.agentauth.model_policy.bootstrap_model_policy_live",
        AsyncMock(return_value={"status": "unavailable", "posture": "enforcing", "posture_verified": True, "reason": "class_default_unavailable"}),
    )
    response = client.post(
        "/internal/v1/agent/bootstrap",
        json={"invocation_id": "native-run", "envelope_digest": envelope_digest(pending.envelope), "model_policy_contract": 1},
        headers={"X-Caller-Identity": "registered-worker-transport", WORKLOAD_HEADER: "pod-token"},
    )
    assert response.status_code == 409 and "credential" not in response.json()
    execution = pending.store._read("TENANT#tenant", "EXEC#native-run")
    assert execution["status"] == {"S": "active"} and execution["workload_binding"] == {"S": "pod-a"}
    assert pending.store._read("TENANT#tenant", "REG#native-run#1") is None
    failed = {
        "metadata": {"uid": "pod-a", "name": "worker-a", "namespace": "adp-agents"},
        "spec": {"serviceAccountName": "agent-scaledjob-sa"},
        "status": {
            "phase": "Failed",
            "containerStatuses": [{"name": "agent-worker", "imageID": "registry/image@" + DIGEST, "state": {"terminated": {"exitCode": 1}}}],
        },
    }
    token = tmp_path / "exit-observer-token"
    token.write_text("offline-gateway-token")
    with httpx.Client(base_url="https://kubernetes.test", transport=httpx.MockTransport(lambda request: httpx.Response(200, json=failed))) as kube:
        verifier = RetainedWorkerExitObserver(client=kube, namespace="adp-agents", service_account="agent-scaledjob-sa", gateway_token_path=token)
        service = GitlabExitedCancellation(pending.store, "events-test", verifier)
        receipt = service.cancel(service.capture("tenant", "native-run", "human"), BODY, before_commit=lambda: None)
    assert receipt["workload_binding"] == "pod-a" and receipt["runtime_authority_issued"] is None
    assert pending.store._read("TENANT#tenant", "EXEC#native-run")["status"] == {"S": "cancelled"}
