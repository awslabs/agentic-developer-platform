"""Real observation loops retain original identities and bounded authority."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import httpx
import pytest
from harness_jobs.identity import OperationRefused

from superplane_executor import node_cleanup
from superplane_executor.plan import Plan


@pytest.fixture
def termination():
    plan = Plan(
        {
            "version": 4,
            "region": "us-east-1",
            "regions": [{"region": "us-east-1"}],
            "provider_account_id": "123456789012",
        },
        "original",
        (),
    )
    ref = plan.resource_reference("instance", "i-original", "us-east-1")
    resource = SimpleNamespace(kind="instance", provider_reference=ref)
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                runtime_deadline=datetime.now(UTC) + timedelta(hours=1)
            )
        )
    )
    describe = Mock()
    session = SimpleNamespace(
        client=Mock(return_value=SimpleNamespace(describe_instances=describe))
    )
    provider = SimpleNamespace(session_for=AsyncMock(return_value=(session, None)))
    authorize = AsyncMock()

    async def observe():
        return await node_cleanup.terminated(
            provider, operation, plan, {ref: resource}, authorize
        )

    return SimpleNamespace(
        operation=operation,
        describe=describe,
        session=session,
        authorize=authorize,
        observe=observe,
        resource=resource,
    )


def ec2(state, instance_id="i-original"):
    return {
        "Reservations": [
            {"Instances": [{"InstanceId": instance_id, "State": {"Name": state}}]}
        ]
    }


@pytest.mark.asyncio
async def test_waits_for_positive_original_termination(termination, monkeypatch):
    termination.describe.side_effect = [
        ec2("shutting-down"),
        ec2("shutting-down"),
        ec2("terminated"),
    ]
    sleep = AsyncMock()
    monkeypatch.setattr(node_cleanup.asyncio, "sleep", sleep)
    observed = await termination.observe()
    assert observed[0]["State"]["Name"] == "terminated"
    assert observed[0]["SuperplaneRegion"] == "us-east-1"
    assert termination.describe.call_args_list == [call(InstanceIds=["i-original"])] * 3
    assert (
        termination.session.client.call_args_list
        == [call("ec2", region_name="us-east-1")] * 3
    )
    assert termination.authorize.await_count == 6
    assert sleep.await_count == 2


@pytest.mark.asyncio
async def test_persistent_shutdown_times_out_without_success(termination, monkeypatch):
    termination.describe.return_value = ec2("shutting-down")
    original_timeout = asyncio.timeout
    limits = []

    def short_timeout(limit):
        limits.append(limit)
        return original_timeout(0.02)

    monkeypatch.setattr(node_cleanup.asyncio, "timeout", short_timeout)
    with pytest.raises(TimeoutError):
        await termination.observe()
    assert limits == [600]
    assert termination.describe.call_count >= 1


@pytest.mark.asyncio
async def test_expired_original_lease_never_reads_compute(termination):
    termination.operation.grant.lease.runtime_deadline = datetime.now(UTC) - timedelta(
        seconds=1
    )
    with pytest.raises(OperationRefused, match="deadline exhausted"):
        await termination.observe()
    termination.describe.assert_not_called()


def test_observation_bound_cannot_extend_original_lease(termination):
    termination.operation.grant.lease.runtime_deadline = datetime.now(UTC) + timedelta(
        seconds=17
    )
    assert 0 < node_cleanup.remaining(termination.operation, 600) <= 17


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response", [{"Reservations": []}, ec2("terminated", "i-replacement")]
)
async def test_missing_or_replaced_instance_cannot_prove_termination(
    termination, response
):
    termination.describe.return_value = response
    with pytest.raises(OperationRefused, match="positive original"):
        await termination.observe()


@pytest.mark.asyncio
async def test_revoked_authority_stops_polling(termination, monkeypatch):
    termination.describe.return_value = ec2("shutting-down")
    termination.authorize.side_effect = [None, None, OperationRefused("revoked")]
    monkeypatch.setattr(node_cleanup.asyncio, "sleep", AsyncMock())
    with pytest.raises(OperationRefused, match="revoked"):
        await termination.observe()
    assert termination.describe.call_count == 1


@pytest.fixture
def pods(monkeypatch):
    owner = {
        "controller": True,
        "kind": "DaemonSet",
        "name": "node-observer",
        "uid": "daemon-uid",
    }
    pod = {
        "metadata": {
            "name": "observer-pod",
            "namespace": "observability",
            "uid": "pod-uid",
            "ownerReferences": [owner],
        },
        "spec": {"nodeName": "original-node"},
    }
    daemon = {
        "metadata": {
            "namespace": "observability",
            "name": "node-observer",
            "uid": "daemon-uid",
        }
    }
    state = SimpleNamespace(pod=pod, owner=owner, daemon=daemon, status=200, calls=[])

    async def request(operation, target, method, path, **kwargs):
        state.calls.append((method, path))
        if path.startswith("/api/v1/namespaces/"):
            return httpx.Response(200, json={"items": []})
        if path.startswith("/api/v1/pods?"):
            return httpx.Response(200, json={"items": [pod]})
        return httpx.Response(state.status, json=daemon)

    monkeypatch.setattr(
        node_cleanup.node_inventory, "decode", lambda _: {"name": "original-node"}
    )
    provider = SimpleNamespace(workspace=SimpleNamespace(request=request))
    state.authorize = AsyncMock()

    async def observe():
        return await node_cleanup.node_pods(
            provider,
            object(),
            {"namespace": "tenant"},
            SimpleNamespace(cluster_name="original"),
            {"node": SimpleNamespace(provider_reference="original-ref")},
            {},
            state.authorize,
        )

    state.observe = observe
    return state


@pytest.mark.asyncio
async def test_actual_daemonset_in_other_namespace_is_preserved(pods):
    assert await pods.observe() == []
    assert pods.calls[-1] == (
        "GET",
        "/apis/apps/v1/namespaces/observability/daemonsets/node-observer",
    )
    assert all(method == "GET" for method, _ in pods.calls)
    assert pods.authorize.await_count == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "uid",
        "namespace",
        "name",
        "403",
        "404",
        "missing-uid",
        "missing-name",
        "missing-namespace",
        "ambiguous",
    ],
)
async def test_unverified_daemonset_never_exempts_pod(pods, failure):
    if failure in {"uid", "namespace", "name"}:
        pods.daemon["metadata"][failure] = "replacement"
    elif failure in {"403", "404"}:
        pods.status = int(failure)
    elif failure == "ambiguous":
        pods.pod["metadata"]["ownerReferences"].append(dict(pods.owner))
    elif failure == "missing-namespace":
        del pods.pod["metadata"]["namespace"]
    else:
        del pods.owner[failure.removeprefix("missing-")]
    with pytest.raises(OperationRefused):
        await pods.observe()


@pytest.mark.asyncio
async def test_unrelated_non_daemonset_workload_still_blocks_drain(pods):
    pods.owner["kind"] = "Job"
    with pytest.raises(OperationRefused, match="unrelated workload"):
        await pods.observe()
