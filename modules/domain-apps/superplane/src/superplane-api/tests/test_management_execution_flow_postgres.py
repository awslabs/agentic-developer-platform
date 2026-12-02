"""Real direct orchestration with namespace credentials and external I/O doubles.

Registration/member issuance has separate database tests. Here the installed
member-target resolver supplies its receipt; the original issue admission,
operation/lease journals, Workspace adapter, hybrid orchestration, and Node
ownership checks run unmocked. This is not live provider acceptance evidence.
"""

import base64
import json
import ssl
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import certifi
from pathlib import Path
import pytest

from app.config import settings
from app.services import direct_execution as direct
from app.services import management_nodes
from app.services.direct_execution import IssueWorkspace
from superplane_executor import registered_target

from tests.test_nebius_execution_postgres import (  # noqa: F401
    installation_postgres_url,
    ledger,
    lifecycle,
    nebius_run,
    registered,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.mark.parametrize("nebius_run", ["nebius", "aws-native"], indirect=True)
async def test_approved_teardown_after_expired_direct_execution(
    management_run,
    ledger,  # noqa: F811
    monkeypatch,
):
    from tests.test_cancelled_cleanup_postgres import (
        approve_cleanup,
        cancel_source,
        expire,
        submit,
        takeover,
    )
    from harness_jobs.identity import OperationRefused
    from app.routers import proxy
    from app.services.provisioning import ProvisioningRefused, ProvisioningUnavailable
    from tests import test_cancelled_cleanup_postgres as cleanup

    # The shared management fixture creates a batch workload. Exercise its
    # public route aliases, which use the same approved deployment teardown.
    monkeypatch.setattr(cleanup, "cancel_deployment", proxy.cancel_batch)
    monkeypatch.setattr(
        cleanup, "preview_deployment_teardown", proxy.preview_batch_teardown
    )
    monkeypatch.setattr(cleanup, "delete_deployment", proxy.delete_batch)

    c = management_run
    assert settings.superplane_operation_dispatch_enabled is False
    first = await c.invoke("launch")
    count = c.cloud.data["node_count"]
    for index in range(count):
        for prefix in (
            "wireguard-node",
            "wireguard-gateway",
            "join-node",
            "finalize-node",
        ):
            await c.invoke(f"{prefix}-{index}")
            if prefix == "finalize-node":
                for _ in range(8):
                    ready = await c.invoke()
                    if next(
                        r["observed"]
                        for r in ready["requests"]
                        if r["action"] == f"finalize-node-{index}"
                    ):
                        break
                else:
                    pytest.fail("node did not finalize")
    original = SimpleNamespace(
        deployment_id=c.deployment_id, operation_id=first["operation_id"]
    )
    await expire(c, original.operation_id)
    await cancel_source(c, original, ledger, monkeypatch)
    await takeover(c, original.operation_id)
    body = await approve_cleanup(c, original)
    with pytest.raises(ProvisioningRefused, match="human approval"):
        await submit(c, original, body.model_copy(update={"approval_id": None}))
    with monkeypatch.context() as paused:
        paused.setattr(settings, "superplane_direct_execution_enabled", False)
        with pytest.raises(ProvisioningUnavailable, match="admission is disabled"):
            await submit(c, original, body)
    async with c.composition.domain_connect() as connection:
        source_metadata = await connection.fetchval(
            "SELECT observation::text FROM controller_execution_accounting WHERE operation_id=$1",
            original.operation_id,
        )
    deleted = await submit(c, original, body)
    assert str(deleted["operation_id"]) != original.operation_id
    assert (await submit(c, original, body))["operation_id"] == deleted["operation_id"]
    with pytest.raises(OperationRefused, match="not approved"):
        await c.invoke("launch")
    result = await c.invoke("down")
    assert result["operation_id"] == deleted["operation_id"]
    await c.invoke("down")
    await c.invoke()
    for index in range(count):
        await c.invoke(f"cleanup-node-{index}")
    for _ in range(3):
        result = await c.invoke()
        if result["cleanup_confirmed"]:
            break
    assert result["cleanup_confirmed"]
    assert not c.cloud.exists and not c.kube.nodes
    assert not c.cloud.activations and not c.cloud.managed
    assert c.provider_calls.count("/down") == 1
    assert c.cloud.launches == 1
    async with c.composition.domain_connect() as connection:
        assert source_metadata == await connection.fetchval(
            "SELECT observation::text FROM controller_execution_accounting WHERE operation_id=$1",
            original.operation_id,
        )


@pytest.fixture
async def management_run(nebius_run, monkeypatch, tmp_path):  # noqa: F811
    c = nebius_run
    data = c.cloud.data
    metadata = {
        "org_id": str(c.org_id),
        "workspace_id": str(c.workload_id),
        "cluster_id": "10000000-0000-0000-0000-000000000001",
        "cluster_arn": data["cluster_arn"],
        "namespace": data["namespace"],
        "namespace_uid": "fixture-namespace-uid",
        "generation": "a" * 64,
        "revision": 1,
        "scope": "mutator",
        "service_account_uid": "fixture-member-uid",
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    original_target = registered_target.require_current

    async def member_target(*args, **kwargs):
        result = await original_target(*args, **kwargs)
        if not kwargs.get("with_membership", False):
            return result
        binding, _ = result
        return binding, {
            "cluster_id": metadata["cluster_id"],
            "membership_credential": deepcopy(metadata),
            "platform_eligible": True,
        }

    monkeypatch.setattr(registered_target, "require_current", member_target)
    monkeypatch.setattr(direct, "IssueWorkspace", IssueWorkspace)
    monkeypatch.setattr(settings, "superplane_management_api_server", data["endpoint"])
    monkeypatch.setattr(settings, "superplane_workspace_credentials_dir", str(tmp_path))
    ca = (
        Path(certifi.where()).read_text().split("-----END CERTIFICATE-----")[0]
        + "-----END CERTIFICATE-----\n"
    )
    kubeconfig = {
        "apiVersion": "v1",
        "kind": "Config",
        "current-context": data["cluster_arn"],
        "clusters": [
            {
                "name": "target",
                "cluster": {
                    "server": data["endpoint"],
                    "certificate-authority-data": base64.b64encode(
                        ca.encode()
                    ).decode(),
                },
            }
        ],
        "contexts": [
            {
                "name": data["cluster_arn"],
                "context": {
                    "cluster": "target",
                    "user": "member",
                    "namespace": data["namespace"],
                },
            }
        ],
        "users": [{"name": "member", "user": {"token": "fixture-member-token"}}],
        "extensions": [{"name": "superplane.aws-e/membership", "extension": metadata}],
    }
    c.member_metadata = metadata
    c.member_document = kubeconfig
    c.member_file = tmp_path / (str(c.workload_id) + ".kubeconfig")
    c.member_file.write_text(json.dumps(kubeconfig))
    c.management_calls = []
    c.member_calls = []
    real_client = httpx.AsyncClient

    async def member_transport(request):
        c.member_calls.append((request.method, request.url.path))
        assert request.headers["authorization"] == "Bearer fixture-member-token"
        assert request.method == "POST"
        assert request.url.path == "/apis/authentication.k8s.io/v1/selfsubjectreviews"
        return httpx.Response(
            201,
            json={
                "status": {
                    "userInfo": {
                        "uid": metadata["service_account_uid"],
                        "username": f"system:serviceaccount:{data['namespace']}:sp-mutator-{'a' * 24}-{metadata['revision']}",
                    }
                }
            },
        )

    def client(**kwargs):
        # Keep the existing SkyPilot HTTP transport double. Namespace traffic
        # passes through actual Workspace.credentials and its pinned TLS client.
        if "verify" in kwargs:
            assert kwargs["verify"].verify_mode == ssl.CERT_REQUIRED
            kwargs["transport"] = httpx.MockTransport(member_transport)
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)

    async def node_transport(context, method, path, *, body=None, **kwargs):
        await context.verify()
        c.management_calls.append((method, path))
        if "certificatesigningrequests" in path:
            assert method == "GET"
            return httpx.Response(200, json={"items": [], "metadata": {}})
        if path.startswith("/apis/cilium.io/v2/ciliumnodes/"):
            name = path.rsplit("/", 1)[1]
            node = c.kube.nodes[name]
            index = int(name.removeprefix("mi-"), 16)
            return httpx.Response(
                200,
                json={
                    "metadata": {
                        "name": name,
                        "uid": "cilium-" + name,
                        "ownerReferences": [
                            {
                                "apiVersion": "v1",
                                "kind": "Node",
                                "name": name,
                                "uid": node["metadata"]["uid"],
                            }
                        ],
                    },
                    "spec": {"ipam": {"podCIDRs": [f"10.211.{index}.0/24"]}},
                },
            )
        assert path.startswith("/api/v1/nodes/"), path
        name = path.rsplit("/", 1)[1]
        node = c.kube.nodes.get(name)
        if node is None:
            return httpx.Response(404)
        node.setdefault("apiVersion", "v1")
        node.setdefault("kind", "Node")
        node["metadata"].setdefault("resourceVersion", "1")
        if method == "PATCH":
            assert body[:3] == [
                {
                    "op": "test",
                    "path": "/metadata/uid",
                    "value": node["metadata"]["uid"],
                },
                {
                    "op": "test",
                    "path": "/spec/providerID",
                    "value": node["spec"]["providerID"],
                },
                {"op": "test", "path": "/metadata/resourceVersion", "value": "1"},
            ]
            node["metadata"]["labels"] = body[3]["value"]
        elif method == "DELETE":
            assert body["preconditions"] == {
                "uid": node["metadata"]["uid"],
                "resourceVersion": "1",
            }
            del c.kube.nodes[name]
        else:
            assert method == "GET"
        return httpx.Response(200, json=deepcopy(node))

    monkeypatch.setattr(management_nodes, "request", node_transport)
    return c


@pytest.mark.parametrize(
    "nebius_run",
    [
        {"provider": provider, "node_count": 4, "routed_pods": True}
        for provider in ("nebius", "aws-native")
    ],
    indirect=True,
)
async def test_management_identity_through_launch_join_readiness_and_cleanup(
    management_run,
):
    c = management_run
    launched = await c.invoke("launch")
    assert launched["management_namespace"] is True
    assert launched["requests"][0]["status"] == "SUCCEEDED"
    assert c.member_calls == [
        ("POST", "/apis/authentication.k8s.io/v1/selfsubjectreviews")
    ]
    await c.invoke("launch")
    assert c.cloud.launches == 1
    for index in range(4):
        for prefix in (
            "wireguard-node",
            "wireguard-gateway",
            "join-node",
            "finalize-node",
        ):
            await c.invoke(f"{prefix}-{index}")
            if prefix == "finalize-node":
                # Labels, certificates and routing advance on separate polls.
                for _ in range(6):
                    progress = await c.invoke()
                    if next(
                        r["observed"]
                        for r in progress["requests"]
                        if r["action"] == f"finalize-node-{index}"
                    ):
                        break
                else:
                    pytest.fail("original node finalization did not complete")
    ready = await c.invoke()
    assert len(ready["nodes"]) == len(ready["node_observations"]) == 4
    assert all(node["ready"] and node["gpus"] == 1 for node in ready["nodes"])
    assert all(
        node["metadata"]["labels"]["superplane.ai/capacity"] == ready["cluster_name"]
        for node in ready["node_observations"]
    )
    workload = ready["workload"][0]
    assert workload["metadata"]["namespace"] == c.cloud.data["namespace"]
    assert workload["spec"]["parallelism"] == 4
    await c.invoke("down")
    await c.invoke()
    # Management cleanup deletes only the original UID-bound Nodes itself;
    # unlike the dedicated-cluster fixture the test does not clear Nodes first.
    for index in range(4):
        await c.invoke(f"cleanup-node-{index}")
    final = await c.invoke()
    if not final["cleanup_confirmed"]:
        final = await c.invoke()
    assert final["cleanup_confirmed"] is True
    assert not c.kube.nodes and not c.cloud.activations and not c.cloud.managed
    assert c.provider_calls.count("/launch") == c.provider_calls.count("/down") == 1
    routes = [
        json.loads(v["StandardOutputContent"])["pod_cidr"]
        for v in c.cloud.commands.values()
        if "gateway-pod-route-configured" in v["StandardOutputContent"]
    ]
    assert sorted(routes) == [f"10.211.{i}.0/24" for i in range(4)]
    assert len({node["gateway_vpc_ip"] for node in ready["nodes"]}) == 4
    assert sum(method == "PATCH" for method, _ in c.management_calls) == 4
    assert sum(method == "DELETE" for method, _ in c.management_calls) == 4


@pytest.mark.parametrize("nebius_run", ["nebius"], indirect=True)
@pytest.mark.parametrize("mounted_newer", [False, True])
async def test_projection_rotation_before_launch_submits_once(
    management_run, monkeypatch, mounted_newer
):
    c = management_run
    if mounted_newer:
        document = deepcopy(c.member_document)
        document["extensions"][0]["extension"]["revision"] = 2
        document["extensions"][0]["extension"]["service_account_uid"] = (
            "next-member-uid"
        )
        c.member_file.write_text(json.dumps(document))
    else:
        c.member_metadata.update(revision=2, service_account_uid="next-member-uid")
    waits = []

    async def projection_catches_up(seconds):
        waits.append(seconds)
        c.member_file.write_text(json.dumps(c.member_document))

    monkeypatch.setattr(direct, "asyncio", SimpleNamespace(sleep=projection_catches_up))
    result = await c.invoke("launch")
    assert waits == [2]
    assert result["requests"][0]["status"] == "SUCCEEDED"
    assert c.cloud.launches == 1 and c.provider_calls.count("/launch") == 1
    assert len(c.member_calls) == 1


@pytest.mark.parametrize("nebius_run", ["nebius"], indirect=True)
async def test_persistent_projection_lag_never_submits_capacity(
    management_run, monkeypatch
):
    from superplane_executor.workspace import MemberProjectionPending

    c = management_run
    c.member_metadata.update(revision=2, service_account_uid="next-member-uid")
    elapsed = [0]
    started = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return started.astimezone(tz) + timedelta(seconds=elapsed[0])

    async def wait(seconds):
        elapsed[0] += seconds

    monkeypatch.setattr(direct, "datetime", Clock)
    monkeypatch.setattr(direct, "asyncio", SimpleNamespace(sleep=wait))
    with pytest.raises(MemberProjectionPending):
        await c.invoke("launch")
    assert 58 <= elapsed[0] <= 60
    assert c.cloud.launches == 0 and "/launch" not in c.provider_calls
    assert not c.member_calls
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent"
            )
            == 0
        )
