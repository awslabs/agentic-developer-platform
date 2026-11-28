"""Original SSM membership, native join/readiness and shared-node isolation."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.workspace import Workspace

from app.services import management_nodes as nodes
from app.services.direct_execution import IssueWorkspace
from app.services.nebius_execution import IssueNebiusProvider


@pytest.mark.asyncio
async def test_failed_join_cleanup_retains_only_fresh_node_absence(
    allocation, monkeypatch
):
    from harness_jobs.inventory import AllocationResource, ResourcePresence
    from app.services.nebius_execution import NebiusFinalizer, cleanup_activation

    provider, node, _ = allocation
    name = node["metadata"]["name"]
    wire = AsyncMock(return_value=httpx.Response(404))
    monkeypatch.setattr(nodes, "request", wire)
    # The failed join registered with SSM but never created an observable Node.
    assert await provider.observe_node(0) is None
    assert not provider.meta.get("nodes")
    provider.meta["cleanup_node_names"] = {"0": name}
    activation = provider.meta["activations"]["0"]
    activation.update(name="original", tags={})
    provider.plan.hybrid["role_arn"] = "arn:aws:iam::123456789012:role/node"
    remaining = {"activation": True, "managed": True}

    async def aws(service, method, **kwargs):
        assert service == "ssm"
        if method == "describe_activations":
            return {
                "ActivationList": [
                    {
                        "ActivationId": "original-activation",
                        "DefaultInstanceName": "original",
                        "IamRole": "node",
                        "Tags": [],
                    }
                ]
                if remaining["activation"]
                else []
            }
        if method == "describe_instance_information":
            return {
                "InstanceInformationList": [
                    {
                        "ActivationId": "original-activation",
                        "ResourceType": "ManagedInstance",
                        "InstanceId": name,
                    }
                ]
                if remaining["managed"]
                else []
            }
        if method == "deregister_managed_instance":
            assert kwargs == {"InstanceId": name}
            remaining["managed"] = False
            return {}
        assert method == "delete_activation" and kwargs == {
            "ActivationId": "original-activation"
        }
        remaining["activation"] = False
        return {}

    provider.aws = AsyncMock(side_effect=aws)
    await cleanup_activation(provider, 0)
    assert activation["state"] == "cleaned" and not any(remaining.values())
    provider.meta["steps"] = {
        "cleanup-node-0": {"cleaned": True, "request_id": "original-cleanup"}
    }
    finalizer = object.__new__(NebiusFinalizer)
    finalizer.provider = provider
    reference = "node:" + name + ":"
    resource = AllocationResource(
        reference, "aws", reference, "kubernetes_node", frozenset({"original-join"})
    )
    wire.reset_mock()
    result = await finalizer.observe(
        provider.context.operation, provider.context.target, provider.plan, resource
    )
    assert result.presence is ResourcePresence.ABSENT and result.queried_by == reference
    wire.assert_awaited_once_with(provider.context, "GET", "/api/v1/nodes/" + name)
    assert not provider.meta.get("nodes")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["foreign", "activation_unfinished", "cleanup_unfinished", "live_node"]
)
async def test_retained_cleanup_name_never_adopts_or_expands_authority(
    allocation, monkeypatch, fault
):
    provider, node, _ = allocation
    name = node["metadata"]["name"]
    provider.aws.return_value = {"InstanceInformationList": []}
    provider.meta["activations"]["0"]["state"] = "cleaned"
    provider.meta["steps"] = {"cleanup-node-0": {"cleaned": True}}
    provider.meta["cleanup_node_names"] = {"0": name}
    wire = AsyncMock(return_value=httpx.Response(404))
    monkeypatch.setattr(nodes, "request", wire)
    if fault == "foreign":
        name = "mi-" + "2" * 17
    elif fault == "activation_unfinished":
        provider.meta["activations"]["0"]["state"] = "cleaning"
    elif fault == "cleanup_unfinished":
        provider.meta["steps"]["cleanup-node-0"]["cleaned"] = False
    else:
        # Even matching labels/providerID cannot replace the missing original UID.
        wire.return_value = httpx.Response(200, json=node)
    with pytest.raises(OperationRefused):
        await provider.workspace.request(
            provider.context.operation,
            provider.context.target,
            "GET",
            "/api/v1/nodes/" + name,
        )
    assert wire.await_count == int(fault == "live_node")
    assert not provider.meta.get("nodes")


@pytest.fixture
def allocation(monkeypatch):
    name = "mi-" + "1" * 17
    arn = "arn:aws:eks:us-east-1:123456789012:cluster/platform"
    target = {
        "cluster_id": "cluster-w1",
        "cluster_arn": arn,
        "namespace": "sp-w1",
        "endpoint": "https://management.example",
        "membership_credential": {"workspace_id": "w1"},
        "platform_eligible": True,
    }
    operation = SimpleNamespace(
        grant=SimpleNamespace(lease=SimpleNamespace(workspace_id="w1")),
        request=SimpleNamespace(parameters={}),
    )
    context = SimpleNamespace(
        target=target,
        operation=operation,
        verify=AsyncMock(),
        intent=SimpleNamespace(workspace_id="w1"),
    )
    monkeypatch.setattr(
        "app.services.direct_execution.settings.superplane_management_api_server",
        target["endpoint"],
    )
    workspace = IssueWorkspace(context)
    provider = object.__new__(IssueNebiusProvider)
    provider.context, provider.workspace = context, workspace
    provider.plan = SimpleNamespace(
        cluster_name="capacity-w1",
        data={"cluster_arn": arn, "node_count": 1, "workload": {"gpu_count": 1}},
        hybrid={"nodes": [{"gateway_vpc_ip": "10.20.0.5"}]},
        region_bindings=[{"region": "us-east-1"}],
    )
    provider.meta = {
        "allocated_instance_ids": ["i-" + "2" * 17],
        "activations": {"0": {"activation_id": "original-activation"}},
    }
    provider.aws = AsyncMock(
        return_value={
            "InstanceInformationList": [
                {
                    "ActivationId": "original-activation",
                    "ResourceType": "ManagedInstance",
                    "InstanceId": name,
                }
            ]
        }
    )
    provider.save = AsyncMock()
    workspace.provider = provider
    node = {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": {
            "name": name,
            "uid": "original-uid",
            "resourceVersion": "9",
            "labels": {
                "eks.amazonaws.com/compute-type": "hybrid",
                "topology.kubernetes.io/region": "us-east-1",
                "topology.kubernetes.io/zone": "us-east-1a",
            },
        },
        "spec": {"providerID": "eks-hybrid:///us-east-1/platform/" + name},
        "status": {
            "addresses": [{"type": "InternalIP", "address": "10.20.0.5"}],
            "conditions": [{"type": "Ready", "status": "True"}],
            "allocatable": {"nvidia.com/gpu": "1"},
        },
    }
    calls = []

    async def transport(ctx, method, path, **kwargs):
        calls.append((method, path, kwargs))
        if "certificatesigningrequests" in path:
            return httpx.Response(200, json={"items": []})
        assert path == "/api/v1/nodes/" + name
        if method == "PATCH":
            patch = kwargs["body"]
            assert patch[:3] == [
                {"op": "test", "path": "/metadata/uid", "value": "original-uid"},
                {
                    "op": "test",
                    "path": "/spec/providerID",
                    "value": node["spec"]["providerID"],
                },
                {"op": "test", "path": "/metadata/resourceVersion", "value": "9"},
            ]
            node["metadata"]["labels"] = patch[3]["value"]
        return httpx.Response(200, json=deepcopy(node))

    monkeypatch.setattr(nodes, "request", transport)
    return provider, node, calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "retained",
    [{}, {"activations": {}}, {"activations": {"1": {"activation_id": "sibling"}}}],
)
async def test_prejoin_cleanup_needs_no_node_authority(allocation, retained):
    provider, _, calls = allocation
    provider.meta = deepcopy(retained)
    await nodes.delete(provider, 0)
    provider.aws.assert_not_awaited()
    provider.save.assert_not_awaited()
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", [{}, {"state": "creating"}])
async def test_uncertain_activation_refuses_node_cleanup(allocation, intent):
    provider, _, calls = allocation
    provider.meta["activations"]["0"] = intent
    with pytest.raises(OperationRefused, match="Original activation is unavailable"):
        await nodes.delete(provider, 0)
    provider.aws.assert_not_awaited()
    assert calls == []


@pytest.mark.asyncio
async def test_saved_node_without_activation_refuses_cleanup(allocation):
    provider, _, calls = allocation
    await provider.observe_node(0)
    provider.meta.pop("activations")
    calls.clear()
    provider.aws.reset_mock()
    with pytest.raises(
        OperationRefused, match="Node is outside the original allocation"
    ):
        await nodes.delete(provider, 0)
    provider.aws.assert_not_awaited()
    assert calls == []


@pytest.mark.asyncio
async def test_original_join_prepare_ready_and_delete(allocation):
    provider, node, calls = allocation
    receipt = await provider.observe_node(0)
    assert receipt["uid"] == "original-uid"
    assert receipt["instance_id"] == "i-" + "2" * 17
    assert provider.aws.call_args.kwargs["Filters"] == [
        {"Key": "ActivationIds", "Values": ["original-activation"]}
    ]
    calls.clear()
    assert not await nodes.prepare(provider, 0)  # labels are a separate poll
    calls.clear()
    assert await nodes.prepare(provider, 0)
    assert (
        sum(
            method == "GET" and path.startswith("/api/v1/nodes/")
            for method, path, _ in calls
        )
        == 1
    )
    instance = {
        "InstanceId": receipt["instance_id"],
        "SuperplaneRegion": "us-east-1",
        "Placement": {"AvailabilityZone": "us-east-1a"},
        "SuperplaneHybridNode": {
            "managed_instance_id": receipt["name"],
            "node_uid": receipt["uid"],
        },
    }
    assert await provider.workspace.ready_nodes(
        provider.context.operation, provider.context.target, provider.plan, [instance]
    )
    assert await provider.workspace.verified_nodes(
        provider.context.operation, provider.context.target, provider.plan, [instance]
    ) == {
        receipt["name"]: (
            receipt["uid"],
            receipt["provider_id"],
            "us-east-1",
            "us-east-1a",
            receipt["instance_id"],
        )
    }
    provider.plan.data["provider_account_id"] = "123456789012"
    instance["State"] = {"Name": "running"}
    provider.instances = AsyncMock(return_value=[instance])
    pod = {"metadata": {"uid": "pod-w1"}, "spec": {"nodeName": receipt["name"]}}
    placement = await provider.verify_pod_allocation(
        provider.context.operation,
        provider.context.target,
        provider.plan,
        pod,
        provider.context.verify,
    )
    assert placement[1:4] == ("pod-w1", receipt["name"], "original-uid")
    pod["spec"]["nodeName"] = "platform-node"
    with pytest.raises(OperationRefused):
        await provider.verify_pod_allocation(
            provider.context.operation,
            provider.context.target,
            provider.plan,
            pod,
            provider.context.verify,
        )
    node["status"]["allocatable"]["nvidia.com/gpu"] = "0"
    assert not await provider.workspace.ready_nodes(
        provider.context.operation, provider.context.target, provider.plan, [instance]
    )
    await nodes.delete(provider, 0)
    deletion = next(c for c in calls if c[0] == "DELETE")
    assert deletion[2]["body"]["preconditions"] == {
        "uid": "original-uid",
        "resourceVersion": "9",
    }
    assert node["metadata"]["labels"]["eks.amazonaws.com/compute-type"] == "hybrid"


@pytest.mark.asyncio
async def test_original_finalize_observation_prepares_before_gpu_readiness(
    allocation, monkeypatch
):
    from contextlib import asynccontextmanager
    from app.services import nebius_execution

    provider, node, calls = allocation

    @asynccontextmanager
    async def acquire():
        yield object()

    provider.execution_pool = SimpleNamespace(acquire=acquire)
    provider.context.runtime = SimpleNamespace(observe=AsyncMock())
    provider.plan.data["max_gpus_per_node"] = 1
    monkeypatch.setattr(
        nebius_execution,
        "read_call",
        AsyncMock(return_value=SimpleNamespace(outcome=None)),
    )
    row = {"operation_kind": "finalize-node-0", "idempotency_key": "original-finalize"}
    result = {"managed_node_id": node["metadata"]["name"]}

    async def poll():
        provider._node_preparation_attempted = False
        provider._node_documents = {}
        return await nebius_execution.observe(provider, row, "SUCCEEDED", result)

    node["status"]["allocatable"]["nvidia.com/gpu"] = "0"
    assert await poll() is None  # labels
    assert any(c[0] == "PATCH" for c in calls)
    assert await poll() is None  # certificates checked
    assert await poll() is None  # GPU is not ready
    provider.context.runtime.observe.assert_not_awaited()
    node["status"]["allocatable"]["nvidia.com/gpu"] = "1"
    assert await poll() is True
    provider.context.runtime.observe.assert_awaited_once()
    assert sum(c[0] == "PATCH" for c in calls) == 1


@pytest.mark.parametrize(
    "change", [None, "node_uid", "name", "multiple", "outside", "ipv6", "owner"]
)
def test_cilium_range_requires_one_original_node_owned_slice(change):
    receipt = {"name": "mi-" + "1" * 17, "uid": "original-node"}
    document = {
        "metadata": {
            "name": receipt["name"],
            "uid": "cilium-uid",
            "ownerReferences": [
                {
                    "apiVersion": "v1",
                    "kind": "Node",
                    "name": receipt["name"],
                    "uid": receipt["uid"],
                }
            ],
        },
        "spec": {"ipam": {"podCIDRs": ["10.211.0.0/24"]}},
    }
    if change == "node_uid":
        document["metadata"]["ownerReferences"][0]["uid"] = "replacement"
    elif change == "name":
        document["metadata"]["name"] = "mi-" + "2" * 17
    elif change == "multiple":
        document["spec"]["ipam"]["podCIDRs"].append("10.211.1.0/24")
    elif change == "outside":
        document["spec"]["ipam"]["podCIDRs"] = ["10.212.0.0/24"]
    elif change == "ipv6":
        document["spec"]["ipam"]["podCIDRs"] = ["fd00::/64"]
    elif change == "owner":
        document["metadata"]["ownerReferences"] = []
    if change is None:
        assert nodes.validate_pod_range(document, receipt, "10.211.0.0/22") == {
            "node_name": receipt["name"],
            "node_uid": receipt["uid"],
            "cilium_node_uid": "cilium-uid",
            "pod_cidr": "10.211.0.0/24",
        }
    else:
        with pytest.raises(OperationRefused):
            nodes.validate_pod_range(document, receipt, "10.211.0.0/22")


@pytest.mark.asyncio
async def test_finalize_pod_route_waits_for_exact_gateway_receipt(monkeypatch):
    from app.services import nebius_execution

    binding = {
        "node_name": "mi-" + "1" * 17,
        "node_uid": "node-uid",
        "cilium_node_uid": "cilium-uid",
        "pod_cidr": "10.211.0.0/24",
    }
    monkeypatch.setattr(nodes, "pod_range", AsyncMock(return_value=binding))
    monkeypatch.setattr(
        nebius_execution, "gateway_command", lambda *a, **kw: ("exact-command", {})
    )
    request = "11111111-1111-4111-8111-111111111111"
    gateway = "i-" + "2" * 17
    provider = SimpleNamespace(
        plan=SimpleNamespace(hybrid={"gateway": {"instance_id": gateway}}),
        scope={"operation_id": "original"},
        meta={},
        save=AsyncMock(),
        aws=AsyncMock(),
    )
    provider.aws.return_value = {"Command": {"CommandId": request}}
    assert not await nebius_execution.prepare_pod_route(provider, 0)
    assert provider.aws.call_args.kwargs["Parameters"]["commands"] == ["exact-command"]
    provider.aws.return_value = {
        "CommandId": request,
        "InstanceId": gateway,
        "Status": "InProgress",
    }
    assert not await nebius_execution.prepare_pod_route(provider, 0)
    provider.aws.return_value = {
        "CommandId": request,
        "InstanceId": gateway,
        "Status": "Success",
        "ResponseCode": 0,
        "StandardOutputContent": '{"status":"gateway-pod-route-configured","pod_cidr":"10.211.0.0/24"}',
    }
    assert await nebius_execution.prepare_pod_route(provider, 0)
    assert provider.meta["pod_routes"]["0"]["configured"]
    provider.aws.return_value["StandardOutputContent"] = (
        '{"status":"gateway-pod-route-configured","pod_cidr":"10.211.1.0/24"}'
    )
    with pytest.raises(OperationRefused):
        await nebius_execution.prepare_pod_route(provider, 0)
    assert [a.args[:2] for a in provider.aws.call_args_list].count(
        ("ssm", "send_command")
    ) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["platform-node", "mi-" + "3" * 17, "mi-" + "1" * 17 + "/../platform"]
)
async def test_never_reads_or_mutates_platform_or_w2_nodes(allocation, name):
    provider, _, calls = allocation
    with pytest.raises(OperationRefused):
        await provider.workspace.request(
            provider.context.operation,
            provider.context.target,
            "GET",
            "/api/v1/nodes/" + name,
        )
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed", ["uid", "provider", "workspace", "capacity", "address"]
)
async def test_changed_node_or_foreign_labels_refuse_before_mutation(
    allocation, changed
):
    provider, node, calls = allocation
    await provider.observe_node(0)
    if changed == "uid":
        node["metadata"]["uid"] = "replacement"
    elif changed == "provider":
        node["spec"]["providerID"] = "aws:///us-east-1a/i-33333333333333333"
    elif changed == "address":
        node["status"]["addresses"][0]["address"] = "10.20.0.6"
    else:
        node["metadata"]["labels"]["superplane.ai/" + changed] = "w2"
    with pytest.raises((OperationRefused, ValueError)):
        await nodes.prepare(provider, 0)
    with pytest.raises((OperationRefused, ValueError)):
        await nodes.delete(provider, 0)
    assert not any(c[0] in {"PATCH", "PUT", "DELETE"} for c in calls)


@pytest.mark.asyncio
async def test_gpu_readiness_and_default_shared_authority_remain_closed(allocation):
    provider, node, _ = allocation
    with pytest.raises(OperationRefused):
        Workspace.require_dedicated_node_authority(provider.context.target)
    provider.context.target["platform_eligible"] = False
    with pytest.raises(OperationRefused):
        await provider.workspace.ready_nodes(
            provider.context.operation, provider.context.target, provider.plan, []
        )


@pytest.fixture
def serving_request(allocation):
    import base64
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    _, node, _ = allocation
    name = node["metadata"]["name"]
    subject = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "system:nodes"),
            x509.NameAttribute(NameOID.COMMON_NAME, "system:node:" + name),
        ]
    )
    request = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(subject)
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName(name),
                    x509.IPAddress(ipaddress.ip_address("10.20.0.5")),
                ]
            ),
            critical=False,
        )
        .sign(
            rsa.generate_private_key(public_exponent=65537, key_size=2048),
            hashes.SHA256(),
        )
    )
    return {
        "apiVersion": "certificates.k8s.io/v1",
        "kind": "CertificateSigningRequest",
        "metadata": {"name": "csr-original", "uid": "csr-uid", "resourceVersion": "12"},
        "spec": {
            "signerName": "kubernetes.io/kubelet-serving",
            "username": "system:node:" + name,
            "groups": ["system:nodes", "system:authenticated"],
            "usages": ["digital signature", "key encipherment", "server auth"],
            "request": base64.b64encode(
                request.public_bytes(serialization.Encoding.PEM)
            ).decode(),
        },
        "status": {},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "replaced", "wrong_type", "foreign_requester"])
async def test_pending_serving_csr_is_read_individually_before_approval(
    allocation, serving_request, monkeypatch, fault
):
    provider, _, _ = allocation
    assert not await nodes.prepare(provider, 0)  # apply labels first
    # Typed Kubernetes LIST items omit their own TypeMeta. Individual GETs carry it.
    listed = {
        k: deepcopy(v)
        for k, v in serving_request.items()
        if k not in {"kind", "apiVersion"}
    }
    returned = deepcopy(serving_request)
    if fault == "replaced":
        returned["metadata"]["uid"] = "replacement"
    if fault == "wrong_type":
        returned.pop("kind")
    if fault == "foreign_requester":
        returned["spec"]["username"] = "system:node:foreign"
    original_transport = nodes.request
    calls = []
    path = "/apis/certificates.k8s.io/v1/certificatesigningrequests"

    async def transport(ctx, method, url, **kwargs):
        if url.startswith(path):
            calls.append((method, url, kwargs))
            if url == path + "?limit=129":
                return httpx.Response(
                    200,
                    json={
                        "apiVersion": "certificates.k8s.io/v1",
                        "kind": "CertificateSigningRequestList",
                        "items": [listed],
                    },
                )
            if method == "GET":
                assert url == path + "/csr-original"
                return httpx.Response(200, json=returned)
            assert method == "PUT" and url == path + "/csr-original/approval"
            return httpx.Response(200, json=kwargs["body"])
        return await original_transport(ctx, method, url, **kwargs)

    monkeypatch.setattr(nodes, "request", transport)
    if fault:
        with pytest.raises((OperationRefused, ValueError)):
            await nodes.prepare(provider, 0)
        assert not any(method == "PUT" for method, _, _ in calls)
    else:
        assert not await nodes.prepare(provider, 0)  # approval yields to next poll
        assert [(method, url) for method, url, _ in calls] == [
            ("GET", path + "?limit=129"),
            ("GET", path + "/csr-original"),
            ("PUT", path + "/csr-original/approval"),
        ]
        approved = calls[-1][2]["body"]
        assert approved["metadata"] == serving_request["metadata"]
        assert approved["spec"] == serving_request["spec"]
        assert approved["status"]["conditions"][0]["type"] == "Approved"


@pytest.fixture
async def finalized_execution(allocation, monkeypatch):
    from contextlib import asynccontextmanager
    from harness_jobs.execution import CallOutcome
    from app.services import nebius_execution as neo

    provider, node, calls = allocation
    await nodes.prepare(provider, 0)
    calls.clear()
    context = provider.context
    context.intent.id = "original-deployment"
    context.intent.workload_kind = "serving"
    context.record = SimpleNamespace(
        operation_id="original-operation",
        is_terminal=False,
        state=SimpleNamespace(value="running"),
    )
    context.target["registered_binding"] = {
        **context.target,
        "region": "us-east-1",
        "credential_reference_id": "original",
        "role_arn": "original-role",
    }
    provider.plan.data.update(region="eu-north1", provider_account_id="123456789012")
    row = {
        "operation_kind": "finalize-node-0",
        "idempotency_key": "original-finalize",
        "request_id": "original-request",
    }
    rows = [row]
    context.journal = AsyncMock(side_effect=lambda: list(rows))
    lock = SimpleNamespace(
        fetchval=AsyncMock(side_effect=lambda sql, *_: "EXISTS" not in sql),
        execute=AsyncMock(),
    )

    @asynccontextmanager
    async def acquire():
        yield lock

    context.owner = SimpleNamespace(operation_connect=acquire)
    provider.execution_pool = SimpleNamespace(acquire=acquire)
    provider.load = AsyncMock()
    provider.finalizer = lambda: AsyncMock()
    provider.reconcile_failure = AsyncMock(return_value=(False, False))
    provider.workspace.approved_workload = lambda *_: []
    context.runtime = SimpleNamespace(observe=AsyncMock())
    monkeypatch.setattr(
        neo, "SkyPilot", lambda *a, **kw: SimpleNamespace(aclose=AsyncMock())
    )
    monkeypatch.setattr(neo.Plan, "read", lambda *_: provider.plan)
    monkeypatch.setattr(
        neo,
        "read_call",
        AsyncMock(return_value=SimpleNamespace(outcome=CallOutcome.SUCCEEDED)),
    )
    monkeypatch.setattr(
        neo,
        "status_for",
        AsyncMock(
            return_value=("SUCCEEDED", {"managed_node_id": node["metadata"]["name"]})
        ),
    )
    monkeypatch.setattr(
        neo,
        "admitted_steps",
        lambda _: [
            SimpleNamespace(operation_kind=k)
            for k in ("finalize-node-0", "delete_cluster", "cleanup-node-0")
        ],
    )
    monkeypatch.setattr(neo, "submit", AsyncMock())

    async def invoke(action=None):
        return await neo.execute(context, action, provider_type=lambda *_: provider)

    return provider, node, calls, rows, lock, invoke


@pytest.mark.asyncio
async def test_late_serving_csr_after_observed_finalize_is_approved_once(
    finalized_execution, serving_request, monkeypatch
):
    provider, node, calls, _, _, invoke = finalized_execution
    # Finalize is already durable SUCCEEDED, but initially no serving CSR existed.
    assert await invoke()
    assert not any(method == "PUT" for method, _, _ in calls)
    original = nodes.request
    path = "/apis/certificates.k8s.io/v1/certificatesigningrequests"
    pending = deepcopy(serving_request)
    approvals = []

    async def request(ctx, method, url, **kwargs):
        if url == path + "?limit=129":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            k: v
                            for k, v in pending.items()
                            if k not in {"kind", "apiVersion"}
                        }
                    ]
                },
            )
        if url == path + "/csr-original":
            return httpx.Response(200, json=pending)
        if url == path + "/csr-original/approval":
            assert method == "PUT"
            approvals.append(deepcopy(kwargs["body"]))
            pending.update(kwargs["body"])
            return httpx.Response(200, json=pending)
        return await original(ctx, method, url, **kwargs)

    monkeypatch.setattr(nodes, "request", request)
    result = await invoke()
    assert result["requests"][0]["observed"]
    assert len(approvals) == 1
    assert approvals[0]["metadata"] == serving_request["metadata"]
    assert approvals[0]["spec"] == serving_request["spec"]
    assert approvals[0]["status"]["conditions"][0]["type"] == "Approved"
    await invoke()
    assert len(approvals) == 1
    provider.context.runtime.observe.assert_not_awaited()


@pytest.mark.asyncio
async def test_finalize_drains_csr_backlog_within_each_request_budget(
    finalized_execution, serving_request, monkeypatch
):
    from harness_jobs.execution import CallOutcome
    from app.services import nebius_execution as neo
    from app.services import direct_execution
    from app.routers.proxy import direct_capacity_response

    provider, node, calls, _, _, invoke = finalized_execution
    # Start before labels/finalize, with the seven CSRs seen in the failed run.
    node["metadata"]["labels"].pop("superplane.ai/capacity")
    node["metadata"]["labels"].pop("superplane.ai/workspace")
    provider.plan.data["max_gpus_per_node"] = 1
    outcome = SimpleNamespace(outcome=None)
    monkeypatch.setattr(neo, "read_call", AsyncMock(return_value=outcome))

    async def completed(**kwargs):
        outcome.outcome = kwargs["outcome"]

    provider.context.runtime.observe.side_effect = completed
    original = nodes.request
    path = "/apis/certificates.k8s.io/v1/certificatesigningrequests"
    pending = {}
    for index in range(7):
        csr = deepcopy(serving_request)
        csr["metadata"].update(name=f"csr-{index}", uid=f"csr-uid-{index}")
        pending[f"csr-{index}"] = csr
    elapsed, mutations = 0, []

    async def request(ctx, method, url, **kwargs):
        nonlocal elapsed
        # Model measured authorization/transport overhead without a slow test.
        # The old all-at-once implementation exceeds 25 seconds on this backlog.
        elapsed += 2
        if elapsed >= 25:
            raise TimeoutError("simulated request deadline")
        if method in {"PATCH", "PUT"}:
            mutations.append((method, url))
        if url == path + "?limit=129":
            return httpx.Response(200, json={"items": list(pending.values())})
        if url.startswith(path + "/"):
            name = url.removeprefix(path + "/").split("/")[0]
            if method == "PUT":
                pending[name] = deepcopy(kwargs["body"])
            return httpx.Response(200, json=pending[name])
        return await original(ctx, method, url, **kwargs)

    monkeypatch.setattr(nodes, "request", request)

    async def execution(*args):
        return await invoke()

    monkeypatch.setattr(direct_execution, "execute", execution)
    for poll in range(10):
        elapsed, mutations = 3, []  # allow fixed setup overhead on every request
        result = await direct_capacity_response(None, None, None, None, None)
        assert elapsed < 25
        assert len(mutations) <= 1
        assert result["requests"][0]["observed"] is (poll == 9)
    assert outcome.outcome is CallOutcome.SUCCEEDED
    assert all(
        csr["status"]["conditions"][0]["type"] == "Approved" for csr in pending.values()
    )
    provider.context.runtime.observe.assert_awaited_once()
    assert "_node_documents" not in provider.meta
    # A later request must read the live Node again; request data cannot leak.
    node["metadata"]["uid"] = "replacement"
    with pytest.raises(OperationRefused, match="Node authority unavailable"):
        await invoke()


@pytest.mark.asyncio
async def test_late_preparation_rotates_one_original_node_per_poll(
    finalized_execution, monkeypatch
):
    provider, _, _, rows, _, invoke = finalized_execution
    rows.append(
        {**rows[0], "operation_kind": "finalize-node-1", "idempotency_key": "second"}
    )
    prepare = AsyncMock(return_value=True)
    monkeypatch.setattr(nodes, "prepare", prepare)
    for _ in range(4):
        await invoke()
    assert [call.args[1] for call in prepare.await_args_list] == [0, 1, 0, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "dedicated",
        "down",
        "cleanup",
        "unresolved_down",
        "terminal",
        "settled",
        "post",
        "revoked",
    ],
)
async def test_finalized_csr_refresh_preserves_execution_and_cleanup_boundaries(
    finalized_execution, monkeypatch, mode
):
    provider, _, _, rows, lock, invoke = finalized_execution
    prepare = AsyncMock()
    monkeypatch.setattr(nodes, "prepare", prepare)
    if mode == "dedicated":
        provider.context.target.pop("membership_credential")
    elif mode in {"down", "cleanup"}:
        kind = "delete_cluster" if mode == "down" else "cleanup-node-0"
        rows.append(
            {
                "operation_kind": kind,
                "idempotency_key": "original-cleanup",
                "request_id": "original-down",
            }
        )
    elif mode == "unresolved_down":
        # The native teardown intent exists even if submission has no handle yet.
        lock.fetchval.side_effect = None
        lock.fetchval.return_value = True
    elif mode == "terminal":
        provider.context.record.is_terminal = True
    elif mode == "settled":
        provider.context.settled = True
    elif mode == "revoked":

        async def verify(*, require_active=False):
            if require_active:
                raise OperationRefused("original execution lease expired")

        provider.context.verify.side_effect = verify
    if mode == "revoked":
        with pytest.raises(OperationRefused, match="lease expired"):
            await invoke()
    else:
        await invoke("finalize-node-0" if mode == "post" else None)
    prepare.assert_not_awaited()
