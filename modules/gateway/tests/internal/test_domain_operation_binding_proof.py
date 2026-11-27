"""An installed worker is not the same thing as a configured binding or a task receipt."""

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml
from botocore.exceptions import ClientError
from fastapi import HTTPException

from src.auth.agent_registry import AgentRegistryService
from src.internal import domain_operation_binding_proof_routes as proof
from src.internal.domain_operation_routes import DomainScope
from src.internal.domain_operation_store import DomainBinding


def install_controller_fixture(binding, responses):
    # Exercise the actual app-owned template, not a lifecycle pod relabelled
    # as a controller. Those two installations need different dependencies.
    root = Path(__file__).resolve().parents[4]
    document = yaml.safe_load((root / "modules/domain-apps/superplane/executor/deploy/paid-worker.yaml").read_text())
    pod = document["spec"]["jobTargetRef"]["template"]["spec"]
    pod["serviceAccountName"] = binding.worker_service_account
    pod["initContainers"][0]["image"] = "example/controller@sha256:" + "b" * 64
    worker = pod["containers"][0]
    worker["image"] = "example/paid-worker@sha256:" + "a" * 64
    worker["env"].append({"name": "SUPERPLANE_PAID_WORKER_MODE", "value": "native-controller"})
    for volume in pod["volumes"]:
        if volume["name"] == "database":
            volume["secret"]["items"] = [{"key": key, "path": key} for key in ("domain-dsn", "execution-dsn", "ca.pem")]
        if volume["name"] == "provider":
            volume["secret"]["items"] = [{"key": "skypilot-token", "path": "skypilot-token"}]
    responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"] = pod
    responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["metadata"] = document["spec"]["jobTargetRef"]["template"]["metadata"]
    return pod


@pytest.fixture
def installed(tmp_path):
    role = "arn:aws:iam::123456789012:role/paid-worker"
    queue = "https://sqs.us-east-1.amazonaws.com/123456789012/paid-operations"
    binding = DomainBinding(
        domain="superplane",
        org_id="domain-org",
        adp_org_id="tenant",
        producer_registry_id="producer",
        worker_registry_id="worker",
        database_secret_id="domain-db",
        database_schema="superplane_operations",
        domain_database_secret_id="domain-port",
        domain_database_schema="superplane",
        queue_url=queue,
        worker_namespace="domain-system",
        worker_service_account="superplane-paid-worker",
        worker_container="paid-worker",
        worker_image_digests=("sha256:" + "a" * 64,),
        repo="example/source",
        observation_url="https://observation.example",
        observation_credential_secret_id="observation-secret",
    )
    job = {
        "metadata": {"name": binding.worker_scaled_job, "namespace": binding.worker_namespace},
        "spec": {
            "maxReplicaCount": 2,
            "triggers": [{"metadata": {"queueURL": queue, "awsRegion": "us-east-1"}}],
            "jobTargetRef": {
                "template": {
                    "spec": {
                        "serviceAccountName": binding.worker_service_account,
                        "volumes": [
                            {
                                "name": "database",
                                "secret": {
                                    "secretName": "paid-database",
                                    "items": [{"key": key, "path": key} for key in ("domain-dsn", "execution-dsn", "ca.pem")],
                                },
                            }
                        ],
                        "containers": [
                            {
                                "name": binding.worker_container,
                                "image": "example/paid-worker@sha256:" + "a" * 64,
                                "env": [
                                    {"name": "ADP_AGENT_AUTHORITY_ENABLED", "value": "true"},
                                    {"name": "SUPERPLANE_PAID_WORKER_MODE", "value": "native-lifecycle"},
                                ],
                                "envFrom": [{"configMapRef": {"name": "superplane-paid-worker-config"}}],
                            }
                        ],
                    }
                }
            },
        },
    }
    account = {
        "metadata": {
            "namespace": binding.worker_namespace,
            "name": binding.worker_service_account,
            "annotations": {"eks.amazonaws.com/role-arn": role},
        }
    }
    config = {
        "metadata": {"name": "superplane-paid-worker-config", "namespace": binding.worker_namespace},
        "data": {"SUPERPLANE_OPERATION_SCHEMA": binding.database_schema, "SUPERPLANE_DOMAIN_SCHEMA": binding.domain_database_schema},
    }
    responses = {"scaledjobs": job, "serviceaccounts": account, "configmaps": config}
    calls = []

    def transport(request):
        calls.append(request.url.path)
        for kind, response in responses.items():
            if "/" + kind + "/" in request.url.path:
                return httpx.Response(200, json=response)
        return httpx.Response(404)

    token = tmp_path / "gateway-token"
    token.write_text("fictional-token")
    client = httpx.Client(base_url="https://kubernetes.default.svc", transport=httpx.MockTransport(transport))
    runtime = SimpleNamespace(workloads=SimpleNamespace(_gateway_token_path=token, _client=client))
    yield binding, responses, calls, runtime
    client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_mode", ["native-lifecycle", "native-controller"])
@pytest.mark.parametrize("worker_state", ["prepared", "executable"])
async def test_binding_proof_checks_installed_resources_registry_and_queue(installed, monkeypatch, worker_mode, worker_state):
    binding, responses, calls, runtime = installed
    responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]["env"][1]["value"] = worker_mode
    if worker_mode == "native-controller":
        install_controller_fixture(binding, responses)
    body = proof.BindingProofRequest(domain="superplane", org_id=binding.org_id, worker_mode=worker_mode, state=worker_state)
    if worker_state == "prepared":
        responses["scaledjobs"]["metadata"]["annotations"] = {"autoscaling.keda.sh/paused": "true"}
    produced = Mock(return_value=binding)
    monkeypatch.setattr(proof, "producer", produced)

    @asynccontextmanager
    async def connect(_binding):
        async def mapped(_sql, _org):
            return binding.adp_org_id

        yield SimpleNamespace(fetchval=mapped)

    @asynccontextmanager
    async def operation(_binding):
        async def outstanding(_sql, _org):
            return False

        yield SimpleNamespace(fetchval=outstanding)

    role = responses["serviceaccounts"]["metadata"]["annotations"]["eks.amazonaws.com/role-arn"]
    role_id = "AROA11111111111111111"
    registration = {
        "agent_id": {"S": binding.worker_registry_id},
        "role_arn": {"S": role},
        "iam_role_id": {"S": role_id},
        "owner": {"S": "webhook-terraform-domain-operations-v1"},
        "status": {"S": "active"},
        "org_id": {"S": binding.adp_org_id},
        "scope": {"S": "internal"},
        "credential_scopes": {"SS": [proof.EXECUTOR_SCOPE, proof.RECOVERY_SCOPE]},
    }
    registry = AgentRegistryService(table_name="registry")
    registry._dynamodb = Mock(spec=["get_item"])
    registry._dynamodb.get_item.return_value = {"Item": registration}
    registry._iam = Mock(spec=["get_role"])
    registry._iam.get_role.return_value = {"Role": {"Arn": role, "RoleId": role_id}}
    store = SimpleNamespace(table="authority-table", client=SimpleNamespace(describe_table=lambda **_: {"Table": {"TableStatus": "ACTIVE"}}))
    queue = SimpleNamespace(get_queue_attributes=lambda **_: {"Attributes": {"QueueArn": "arn:aws:sqs:us-east-1:123456789012:paid-operations"}})
    monkeypatch.setattr(proof, "domain_connect", connect)
    monkeypatch.setattr(proof, "operation_connect", operation)
    monkeypatch.setattr(proof, "bootstrap_store", lambda: store)
    monkeypatch.setattr(proof, "runtime_for", lambda _binding: runtime)
    monkeypatch.setattr(proof, "get_agent_registry_service", lambda: registry)
    monkeypatch.setattr(proof, "aws_client", lambda _service: queue)
    result = await proof.binding_proof(body, Mock())
    assert result["installed"] is True
    assert result["worker_mode"] == worker_mode
    assert result["state"] == worker_state
    assert result["quiescent"] is (True if worker_state == "prepared" else None)
    assert result["worker_image_digest"] == binding.worker_image_digests[0]
    assert result["worker_role_arn"] == "arn:aws:iam::123456789012:role/paid-worker"
    assert result["operation_schema"] == binding.database_schema
    assert result["producer_registry_id"] == binding.producer_registry_id
    assert result["worker_registry_id"] == binding.worker_registry_id
    assert len(calls) == 3
    assert all("task" not in path and "pod" not in path for path in calls)
    assert produced.call_count == 2
    registry._dynamodb.get_item.assert_called_once_with(
        TableName="registry", Key={"agent_id": {"S": binding.worker_registry_id}}, ConsistentRead=True
    )
    registry._iam.get_role.assert_called_once_with(RoleName="paid-worker")

    environment = responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]["env"]
    environment.append({"name": "SUPERPLANE_OPERATION_SCHEMA", "value": "wrong_schema"})
    with pytest.raises(HTTPException) as mismatched_schema:
        await proof.binding_proof(body, Mock())
    assert mismatched_schema.value.status_code == 503
    assert mismatched_schema.value.detail == "paid worker installation differs from binding"
    registry._iam.get_role.assert_called_once_with(RoleName="paid-worker")
    environment.pop()

    registry._iam.get_role.return_value["Role"]["RoleId"] = "AROA22222222222222222"
    with pytest.raises(HTTPException) as replaced_role:
        await proof.binding_proof(body, Mock())
    assert replaced_role.value.status_code == 503
    assert replaced_role.value.detail == "paid worker registration unavailable"
    registry._iam.get_role.return_value["Role"]["RoleId"] = role_id

    registry._iam.get_role.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "GetRole")
    with pytest.raises(HTTPException) as unavailable_role:
        await proof.binding_proof(body, Mock())
    assert unavailable_role.value.status_code == 503
    assert unavailable_role.value.detail == "paid worker registration unavailable"
    registry._iam.get_role.side_effect = None

    registration["credential_scopes"] = {"SS": []}
    with pytest.raises(HTTPException) as revoked:
        await proof.binding_proof(body, Mock())
    assert revoked.value.status_code == 503

    registration["credential_scopes"] = {"SS": [proof.EXECUTOR_SCOPE, proof.RECOVERY_SCOPE]}
    monkeypatch.setattr(
        proof,
        "aws_client",
        lambda _service: SimpleNamespace(get_queue_attributes=lambda **_: {"Attributes": {"QueueArn": "arn:aws:sqs:us-east-1:123456789012:other"}}),
    )
    with pytest.raises(HTTPException) as replaced_queue:
        await proof.binding_proof(body, Mock())
    assert replaced_queue.value.status_code == 503

    monkeypatch.setattr(proof, "aws_client", lambda _service: queue)
    produced.side_effect = [binding, SimpleNamespace(replaced=True)]
    with pytest.raises(HTTPException) as changed_producer:
        await proof.binding_proof(body, Mock())
    assert changed_producer.value.status_code == 403


@pytest.mark.parametrize(
    "change",
    [
        lambda values: values["scaledjobs"]["metadata"].update({"annotations": {"autoscaling.keda.sh/paused": "true"}}),
        lambda values: values["scaledjobs"]["spec"].update({"maxReplicaCount": 0}),
        lambda values: values["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]["env"][1].update(
            {"value": "native-controller"}
        ),
        lambda values: values["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0].update(
            {"image": "example/paid-worker@sha256:" + "b" * 64}
        ),
        lambda values: values["scaledjobs"]["spec"].update({"triggers": [{"metadata": {"queueURL": "other", "awsRegion": "us-east-1"}}]}),
        lambda values: values["serviceaccounts"]["metadata"]["annotations"].update(
            {"eks.amazonaws.com/role-arn": "arn:aws:iam::999999999999:role/other"}
        ),
        lambda values: values["configmaps"]["data"].update({"SUPERPLANE_OPERATION_SCHEMA": "other"}),
    ],
)
def test_binding_proof_refuses_mismatched_or_inactive_installation(installed, change):
    binding, responses, calls, runtime = installed
    change(responses)
    with pytest.raises(HTTPException) as refusal:
        proof.installed_worker(binding, runtime)
    assert refusal.value.status_code == 503
    assert all("task" not in path for path in calls)


def test_binding_proof_refuses_missing_gateway_kubernetes_token(installed):
    binding, _, calls, runtime = installed
    runtime.workloads._gateway_token_path.unlink()
    with pytest.raises(HTTPException) as refusal:
        proof.installed_worker(binding, runtime)
    assert refusal.value.status_code == 503
    assert not calls


@pytest.mark.parametrize(
    "override",
    [
        {"value": "wrong_schema"},
        {"value": ""},
        {"value": "$(SCHEMA)"},
        {"valueFrom": {"configMapKeyRef": {"name": "other-config", "key": "schema"}}},
        {"valueFrom": {"secretKeyRef": {"name": "other-secret", "key": "schema"}}},
        {"valueFrom": {"fieldRef": {"fieldPath": "metadata.namespace"}}},
    ],
    ids=["different", "empty", "substitution", "config-map", "secret", "field"],
)
def test_binding_proof_refuses_incompatible_container_schema_override(installed, override):
    binding, responses, _, runtime = installed
    environment = responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]["env"]
    environment.append({"name": "SUPERPLANE_OPERATION_SCHEMA", **override})

    with pytest.raises(HTTPException) as refusal:
        proof.installed_worker(binding, runtime)
    assert refusal.value.status_code == 503
    assert refusal.value.detail == "paid worker installation differs from binding"


def test_binding_proof_accepts_matching_container_schema_override(installed):
    binding, responses, _, runtime = installed
    environment = responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]["env"]
    environment.append({"name": "SUPERPLANE_OPERATION_SCHEMA", "value": binding.database_schema})

    digest, _, _ = proof.installed_worker(binding, runtime)
    assert digest == binding.worker_image_digests[0]


@pytest.mark.asyncio
async def test_binding_proof_refuses_unregistered_producer_without_installed_reads(installed, monkeypatch):
    binding, _, calls, _ = installed

    def denied(_request, _body):
        raise HTTPException(403, "producer refused")

    monkeypatch.setattr(proof, "producer", denied)
    with pytest.raises(HTTPException) as refusal:
        await proof.binding_proof(DomainScope(domain="superplane", org_id=binding.org_id), Mock())
    assert refusal.value.status_code == 403
    assert not calls


def test_real_producer_check_rejects_wrong_registry_before_worker_reads(installed, monkeypatch):
    from src.internal import domain_operation_routes

    binding, _, calls, _ = installed
    monkeypatch.setattr(domain_operation_routes, "binding_for", lambda _domain, _org: binding)
    monkeypatch.setattr(domain_operation_routes, "current_registry", lambda _request, _scope: "other")
    with pytest.raises(HTTPException) as refusal:
        domain_operation_routes.producer(Mock(), DomainScope(domain="superplane", org_id=binding.org_id))
    assert refusal.value.status_code == 403
    assert not calls


def test_proof_route_requires_internal_iam_authentication():
    from src.internal.auth_deps import verify_internal_or_irsa

    assert any(dependency.call is verify_internal_or_irsa for dependency in proof.router.routes[0].dependant.dependencies)


@pytest.mark.parametrize("maximum", [1, 4])
def test_prepared_worker_is_attested_only_while_paused(installed, maximum):
    binding, responses, _, runtime = installed
    with pytest.raises(HTTPException):
        proof.installed_worker(binding, runtime, "prepared")
    job = responses["scaledjobs"]
    job["metadata"]["annotations"] = {"autoscaling.keda.sh/paused": "true"}
    job["spec"]["maxReplicaCount"] = maximum
    assert proof.installed_worker(binding, runtime, "prepared")[0] == binding.worker_image_digests[0]
    with pytest.raises(HTTPException):
        proof.installed_worker(binding, runtime, "executable")
    responses["configmaps"]["data"]["SUPERPLANE_DOMAIN_SCHEMA"] = binding.database_schema
    with pytest.raises(HTTPException):
        proof.installed_worker(binding, runtime, "prepared")


@pytest.mark.asyncio
async def test_prepared_proof_refuses_existing_shared_work_before_workload_reads(installed, monkeypatch):
    binding, _, calls, _ = installed
    monkeypatch.setattr(proof, "producer", lambda *_: binding)

    @asynccontextmanager
    async def domain(_):
        async def mapped(*_):
            return binding.adp_org_id

        yield SimpleNamespace(fetchval=mapped)

    @asynccontextmanager
    async def shared(_):
        async def outstanding(*_):
            return True

        yield SimpleNamespace(fetchval=outstanding)

    monkeypatch.setattr(proof, "domain_connect", domain)
    monkeypatch.setattr(proof, "operation_connect", shared)
    with pytest.raises(HTTPException) as refused:
        await proof.binding_proof(proof.BindingProofRequest(domain="superplane", org_id=binding.org_id, state="prepared"), Mock())
    assert refused.value.status_code == 409
    assert calls == []


@pytest.mark.asyncio
async def test_quiescence_proof_does_not_claim_installed_or_read_worker(installed, monkeypatch):
    binding, _, calls, _ = installed
    produced = Mock(return_value=binding)
    monkeypatch.setattr(proof, "producer", produced)

    @asynccontextmanager
    async def domain(_):
        async def mapped(*_):
            return binding.adp_org_id

        yield SimpleNamespace(fetchval=mapped)

    @asynccontextmanager
    async def shared(_):
        async def outstanding(*_):
            return False

        yield SimpleNamespace(fetchval=outstanding)

    monkeypatch.setattr(proof, "domain_connect", domain)
    monkeypatch.setattr(proof, "operation_connect", shared)
    result = await proof.binding_proof(proof.BindingProofRequest(domain="superplane", org_id=binding.org_id, state="quiescent"), Mock())
    assert result["quiescent"] is True
    assert result["installed"] is False
    assert result["org_id"] == binding.org_id
    assert produced.call_count == 2
    assert calls == []


@pytest.mark.parametrize("fault", ["legacy-secret", "sidecar", "legacy-env", "projected-secret", "missing-domain-dsn"])
def test_native_proof_refuses_legacy_or_extra_credential_mounts(installed, fault):
    binding, responses, _, runtime = installed
    pod = responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"]
    if fault == "legacy-secret":
        pod["volumes"].append({"name": "provider", "secret": {"secretName": "legacy"}})
    if fault == "sidecar":
        pod["initContainers"] = [{"name": "controller", "image": "unneeded"}]
    if fault == "legacy-env":
        pod["containers"][0]["env"].append({"name": "SKYPILOT_SERVICE_TOKEN_FILE", "value": "/run/provider/token"})
    if fault == "projected-secret":
        pod["volumes"].append({"name": "extra", "projected": {"sources": [{"secret": {"name": "legacy"}}]}})
    if fault == "missing-domain-dsn":
        pod["volumes"][0]["secret"]["items"].pop(0)
    with pytest.raises(HTTPException) as refused:
        proof.installed_worker(binding, runtime)
    assert refused.value.status_code == 503


@pytest.mark.parametrize(
    "name,attribute", [("SUPERPLANE_OPERATION_SCHEMA", "database_schema"), ("SUPERPLANE_DOMAIN_SCHEMA", "domain_database_schema")]
)
@pytest.mark.parametrize(
    "override",
    [
        {"value": "wrong_schema"},
        {"value": ""},
        {"value": "$(SCHEMA)"},
        {"valueFrom": {"configMapKeyRef": {"name": "other", "key": "schema"}}},
        {"valueFrom": {"secretKeyRef": {"name": "other", "key": "schema"}}},
        {"valueFrom": {"fieldRef": {"fieldPath": "metadata.namespace"}}},
        None,
    ],
)
def test_binding_proof_checks_container_schema_overrides(installed, name, attribute, override):
    binding, responses, _, runtime = installed
    environment = responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]["env"]
    environment.append({"name": name, **(override or {"value": getattr(binding, attribute)})})
    if override is None:
        assert proof.installed_worker(binding, runtime)[0] == binding.worker_image_digests[0]
    else:
        with pytest.raises(HTTPException) as refusal:
            proof.installed_worker(binding, runtime)
        assert refusal.value.status_code == 503


@pytest.mark.parametrize("maximum", [0, 5, True, "1"])
def test_prepared_worker_refuses_invalid_or_unbounded_keda_capacity(installed, maximum):
    binding, responses, _, runtime = installed
    job = responses["scaledjobs"]
    job["metadata"]["annotations"] = {"autoscaling.keda.sh/paused": "true"}
    job["spec"]["maxReplicaCount"] = maximum
    with pytest.raises(HTTPException):
        proof.installed_worker(binding, runtime, "prepared")


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing-controller",
        "credential-mount",
        "mutable-image",
        "root-controller",
        "missing-provider",
        "missing-workspace-path",
        "controller-irsa",
    ],
)
def test_controller_installation_requires_isolated_runtime_dependencies(installed, fault):
    binding, responses, _, runtime = installed
    pod = install_controller_fixture(binding, responses)
    if fault == "missing-controller":
        pod.pop("initContainers")
    elif fault == "credential-mount":
        pod["initContainers"][0]["volumeMounts"].append({"name": "provider", "mountPath": "/run/provider"})
    elif fault == "mutable-image":
        pod["initContainers"][0]["image"] = "example/controller:latest"
    elif fault == "root-controller":
        pod["initContainers"][0]["securityContext"]["runAsUser"] = 0
    elif fault == "missing-provider":
        pod["volumes"] = [value for value in pod["volumes"] if value["name"] != "provider"]
    elif fault == "missing-workspace-path":
        pod["containers"][0]["env"] = [value for value in pod["containers"][0]["env"] if value["name"] != "SUPERPLANE_WORKSPACE_CREDENTIALS_DIR"]
    elif fault == "controller-irsa":
        responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["metadata"]["annotations"].pop("eks.amazonaws.com/skip-containers")
    if fault:
        with pytest.raises(HTTPException) as failure:
            proof.installed_worker(binding, runtime, worker_mode="native-controller")
        assert failure.value.status_code == 503
    else:
        assert proof.installed_worker(binding, runtime, worker_mode="native-controller")[0] == "sha256:" + "a" * 64


def test_lifecycle_shape_cannot_claim_controller_readiness(installed):
    binding, responses, _, runtime = installed
    responses["scaledjobs"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]["env"][1]["value"] = "native-controller"
    with pytest.raises(HTTPException) as failure:
        proof.installed_worker(binding, runtime, worker_mode="native-controller")
    assert failure.value.status_code == 503
