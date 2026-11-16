"""Admitted EKS topology survives control and durable, UID-fenced cleanup."""

from copy import deepcopy

import pytest

from l5_services.adapters.transform.cleanup import cleanup_resources, snapshot_resources
from l5_services.adapters.transform.pod_isolation import validate_node, validate_pod
from l5_services.workers.execution import AuthorityRevoked
from test_isolated_executor import NODE_UID, observation
from test_pod_isolation_readback import TOPOLOGY, kubernetes_defaults, running


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider", "check"])
async def test_live_shaped_admission_retains_topology_and_cleans_only_owned_resources(kind):
    read, control, api, artifacts, pod, path, intent, authority = await running(kind, topology=True)
    kubernetes_defaults(pod)
    if kind == "provider":
        api.logs[path + "/log"] = observation(intent, "completed", patch="", candidate_files={}, candidate_modes={})
        result = await control.collect_provider(intent=intent, authority=authority)
        assert result["native_job_ref"]["native_id"] == "native-a"
    else:
        result = await read()
        assert result["test_count"] == 2
    name = pod["metadata"]["name"]
    checkpoint = await artifacts.read_checkpoint(name=name, authority=authority)
    snapshot = checkpoint["cleanup"]
    assert snapshot["pod_labels"] == pod["metadata"]["labels"]
    assert snapshot["pod_node"] == {"name": "isolated-example", "uid": NODE_UID, "topology": TOPOLOGY}
    assert not set(snapshot["labels"]) & set(TOPOLOGY)
    assert api.objects == {}
    # Poll/recovery uses the durable result and never launches another Pod.
    assert await read()
    assert not any(method == "POST" and request_path.endswith("/pods") for method, request_path, _ in api.calls)
    assert all(0 < details["timeout_seconds"] <= 2 for _, _, details in api.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider", "check"])
@pytest.mark.parametrize("mutation", ["unknown_label", "aws_prefix", "owner_changed", "owner_missing", "region", "zone",
    "node_name", "node_uid", "node_missing", "node_topology_missing", "node_topology_empty", "pod_node"])
async def test_topology_never_weakens_ownership_or_independent_node_fences(kind, mutation):
    read, _, api, artifacts, pod, _, _, _ = await running(kind, topology=True)
    owner = next(key for key in pod["metadata"]["labels"] if key not in TOPOLOGY)
    if mutation == "unknown_label":
        pod["metadata"]["labels"]["topology.kubernetes.io/unknown"] = "foreign"
    elif mutation == "aws_prefix":
        pod["metadata"]["labels"]["eks.amazonaws.com/provider-owned"] = "true"
    elif mutation == "owner_changed":
        pod["metadata"]["labels"][owner] = "foreign"
    elif mutation == "owner_missing":
        del pod["metadata"]["labels"][owner]
    elif mutation in {"region", "zone"}:
        pod["metadata"]["labels"]["topology.kubernetes.io/" + mutation] = "foreign"
    elif mutation == "node_name":
        api.node["metadata"]["name"] = "foreign-node"
    elif mutation == "node_uid":
        api.node["metadata"]["uid"] = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    elif mutation == "node_missing":
        api.node = None
    elif mutation == "node_topology_missing":
        del api.node["metadata"]["labels"]["topology.kubernetes.io/zone"]
    elif mutation == "node_topology_empty":
        api.node["metadata"]["labels"]["topology.kubernetes.io/zone"] = ""
    else:
        pod["spec"]["nodeName"] = "foreign-node"
    with pytest.raises(AuthorityRevoked):
        await read()
    assert not artifacts.client.objects
    assert all(method == "GET" and not request_path.endswith("/log") for method, request_path, _ in api.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider", "check"])
async def test_missing_independent_node_authority_cannot_accept_pod_topology(kind):
    _, _, api, _, pod, _, _, authority = await running(kind, topology=True)
    expected = deepcopy(pod)
    expected["metadata"]["labels"] = {key: value for key, value in pod["metadata"]["labels"].items()
                                      if key not in TOPOLOGY}
    with pytest.raises(AuthorityRevoked, match="node authority"):
        validate_pod(pod, expected)
    with pytest.raises(AuthorityRevoked, match="node authority"):
        await snapshot_resources(api, pod["metadata"]["namespace"], pod, expected["metadata"]["labels"], authority)
    node = validate_node(api.node, name="isolated-example", uid=NODE_UID)
    validate_pod(pod, expected, node=node)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider", "check"])
@pytest.mark.parametrize("mutation", ["unknown_topology", "mismatched_topology"])
async def test_initial_admission_topology_must_match_independent_node(kind, mutation):
    with pytest.raises(AuthorityRevoked, match="topology"):
        await running(kind, topology=True, admission_mutation=mutation)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider", "check"])
@pytest.mark.parametrize("field", ["name", "uid"])
async def test_node_replacement_during_logs_cannot_be_retained(kind, field):
    read, _, api, artifacts, _, _, _, _ = await running(kind, topology=True)
    request = api.request

    def replace_after_log(method, path, **kwargs):
        result = request(method, path, **kwargs)
        if path.endswith("/log"):
            api.node["metadata"][field] = "foreign"
        return result

    api.request = replace_after_log
    with pytest.raises(AuthorityRevoked, match="node qualification"):
        await read()
    assert not artifacts.client.objects
    assert all(method == "GET" for method, _, _ in api.calls)


async def interrupted_cleanup(kind, *, topology=True):
    read, control, api, artifacts, pod, path, intent, authority = await running(kind, topology=topology)
    if kind == "provider":
        api.logs[path + "/log"] = observation(intent, "completed", patch="", candidate_files={}, candidate_modes={})

        async def finish():
            return await control.collect_provider(intent=intent, authority=authority)
    else:
        finish = read
    request = api.request

    def stop_before_cleanup(method, resource_path, **kwargs):
        if method == "PATCH" and resource_path == path:
            raise TimeoutError("synthetic interruption before finalizer removal")
        return request(method, resource_path, **kwargs)

    api.request = stop_before_cleanup
    with pytest.raises(TimeoutError):
        await finish()
    api.request = request
    checkpoint = await artifacts.read_checkpoint(name=pod["metadata"]["name"], authority=authority)
    assert checkpoint is not None and path in api.objects
    api.calls.clear()
    return read, api, pod, path, authority, checkpoint["cleanup"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider", "check"])
@pytest.mark.parametrize("node_state", ["absent", "replaced"])
async def test_durable_terminal_cleanup_survives_original_node_expiry(kind, node_state):
    read, api, _, _, _, _ = await interrupted_cleanup(kind)
    if node_state == "absent":
        api.node = None
    else:
        api.node["metadata"]["uid"] = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    # The same scoped/versioned/hashed checkpoint provenance already authorizes
    # retained resource UIDs. Its validated node topology is equally durable.
    assert await read()
    assert api.objects == {}
    assert not any("/nodes/" in path for _, path, _ in api.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider", "check"])
@pytest.mark.parametrize("mutation", ["pod_uid", "pod_label", "node_name", "node_uid", "missing_node",
    "missing_labels", "unknown_label", "inconsistent_topology", "owner", "node_topology_unknown"])
async def test_retained_topology_cleanup_rejects_drift_and_malformed_authority(kind, mutation):
    _, api, pod, _, authority, snapshot = await interrupted_cleanup(kind)
    labels = deepcopy(snapshot["labels"])
    if mutation == "pod_uid":
        pod["metadata"]["uid"] = "foreign-replacement"
    elif mutation == "pod_label":
        pod["metadata"]["labels"]["topology.kubernetes.io/zone"] = "foreign"
    elif mutation in {"node_name", "node_uid"}:
        snapshot["pod_node"][mutation.removeprefix("node_")] = "foreign"
    elif mutation == "missing_node":
        del snapshot["pod_node"]
    elif mutation == "missing_labels":
        del snapshot["pod_labels"]
    elif mutation == "unknown_label":
        snapshot["pod_labels"]["topology.kubernetes.io/unknown"] = "foreign"
    elif mutation == "inconsistent_topology":
        snapshot["pod_node"]["topology"]["topology.kubernetes.io/zone"] = "foreign"
    elif mutation == "owner":
        snapshot["pod_labels"][next(iter(labels))] = "foreign"
    else:
        snapshot["pod_node"]["topology"]["topology.kubernetes.io/unknown"] = "foreign"
    with pytest.raises(AuthorityRevoked):
        await cleanup_resources(api, snapshot=snapshot, namespace=pod["metadata"]["namespace"],
            name=pod["metadata"]["name"], labels=labels, authority=authority,
            node_name="isolated-example", node_uid=NODE_UID)
    assert api.objects
    assert all(method == "GET" for method, _, _ in api.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider", "check"])
@pytest.mark.parametrize("add_topology", [False, True])
async def test_legacy_checkpoint_keeps_exact_owner_only_pod_labels(kind, add_topology):
    read, api, pod, _, _, snapshot = await interrupted_cleanup(kind, topology=False)
    assert "pod_labels" not in snapshot and "pod_node" not in snapshot
    if add_topology:
        pod["metadata"]["labels"].update(TOPOLOGY)
        with pytest.raises(AuthorityRevoked):
            await read()
        assert all(method == "GET" for method, _, _ in api.calls)
    else:
        assert await read()
        assert api.objects == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "resource_kind"),
                         [("provider", "configmaps"), ("provider", "secrets"), ("check", "configmaps")])
async def test_topology_never_authorizes_auxiliary_resource_labels(kind, resource_kind):
    read, api, _, _, _, _ = await interrupted_cleanup(kind)
    path, resource = next((path, value) for path, value in api.objects.items() if f"/{resource_kind}/" in path)
    resource["metadata"]["labels"].update(TOPOLOGY)
    with pytest.raises(AuthorityRevoked, match="UID or owner"):
        await read()
    assert path in api.objects
    assert not any(method == "DELETE" and resource_path == path for method, resource_path, _ in api.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["provider", "check"])
async def test_snapshot_never_authorizes_topology_on_inputs(kind):
    _, _, api, _, pod, _, _, authority = await running(kind, topology=True)
    labels = {key: value for key, value in pod["metadata"]["labels"].items() if key not in TOPOLOGY}
    resource = next(value for path, value in api.objects.items() if "/configmaps/" in path)
    resource["metadata"]["labels"].update(TOPOLOGY)
    node = validate_node(api.node, name="isolated-example", uid=NODE_UID)
    with pytest.raises(AuthorityRevoked, match="input identity"):
        await snapshot_resources(api, pod["metadata"]["namespace"], pod, labels, authority, node=node)
    assert all(method == "GET" for method, _, _ in api.calls)
