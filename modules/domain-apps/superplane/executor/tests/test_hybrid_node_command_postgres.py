"""Exact hybrid bootstrap, command replay and joined-node receipt on PostgreSQL."""

import base64
import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor import node_command
from superplane_executor.hybrid_node_command import execute
from superplane_executor.node_command_plan import DOCUMENTS, canonical
from tests.conftest import requires_postgres

from test_hybrid_activation_postgres import ACTIVATION, CODE, observed_aws
from test_hybrid_activation_postgres import hybrid as activation_fixture

pytestmark = requires_postgres
pytest_plugins = ("test_hybrid_activation_postgres",)
MANAGED = "mi-0123456789abcdef0"
COMMAND = "abcd1234-1234-1234-1234-123456789abc"


hybrid = activation_fixture


@pytest.fixture
async def command(hybrid):
    fixture = hybrid
    fixture.instance["PrivateIpAddress"] = "10.0.0.10"
    fixture.plan.data["workload"]["gpu_count"] = 1
    fixture.provider.instances = AsyncMock(return_value=[fixture.instance])
    fixture.provider.workspace.request = AsyncMock(
        return_value=httpx.Response(
            200,
            json={
                "metadata": {
                    "name": MANAGED,
                    "uid": "owned-node-uid",
                    "labels": {
                        "eks.amazonaws.com/compute-type": "hybrid",
                        "superplane.ai/capacity": fixture.plan.cluster_name,
                        "superplane.ai/workspace": fixture.operation.grant.lease.workspace_id,
                        "topology.kubernetes.io/region": "us-east-1",
                        "topology.kubernetes.io/zone": "us-east-1a",
                    },
                },
                "spec": {"providerID": "eks-hybrid:///us-west-2/approved/" + MANAGED},
                "status": {
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "allocatable": {"nvidia.com/gpu": "1"},
                    "addresses": [{"type": "InternalIP", "address": "10.0.0.10"}],
                },
            },
        )
    )
    selected = observed_aws(fixture)
    activation = deepcopy(
        fixture.ssm.describe_activations.return_value["ActivationList"][0]
    )
    activation.update(RegistrationsCount=1, Expired=True)
    state = {"created": False, "contract": None, "sends": 0, "lost": False}

    def create_activation(**kwargs):
        state["created"] = True
        return {"ActivationId": ACTIVATION, "ActivationCode": CODE}

    def describe_activations(**kwargs):
        return {"ActivationList": [activation] if state["created"] else []}

    def describe_information(**kwargs):
        if kwargs["Filters"][0]["Key"] == "InstanceIds":
            return {
                "InstanceInformationList": [
                    {
                        "InstanceId": fixture.instance["InstanceId"],
                        "AgentVersion": fixture.plan.node_bootstrap["runtime_manifest"][
                            "ssm_agent_version"
                        ],
                        "PingStatus": "Online",
                        "PlatformType": "Linux",
                    }
                ]
            }
        return {
            "InstanceInformationList": [
                {
                    "InstanceId": MANAGED,
                    "ActivationId": ACTIVATION,
                    "ResourceType": "ManagedInstance",
                    "AgentVersion": fixture.plan.node_bootstrap["runtime_manifest"][
                        "ssm_agent_version"
                    ],
                    "PingStatus": "Online",
                    "PlatformType": "Linux",
                }
            ]
        }

    def send_command(**kwargs):
        state["sends"] += 1
        state["contract"] = json.loads(
            base64.b64decode(kwargs["Parameters"]["Contract"][0])
        )
        assert kwargs["InstanceIds"] == [fixture.instance["InstanceId"]]
        assert kwargs["DocumentHash"] == DOCUMENTS["hybrid-bootstrap"][1]
        if state["lost"]:
            raise TimeoutError("accepted reply lost")
        return {"Command": {"CommandId": COMMAND}}

    fixture.ssm.create_activation.side_effect = create_activation
    fixture.ssm.describe_activations.side_effect = describe_activations
    fixture.ssm.describe_instance_information = Mock(side_effect=describe_information)
    fixture.ssm.send_command = Mock(side_effect=send_command)
    fixture.ssm.list_commands = Mock(return_value={"Commands": []})
    fixture.ssm.get_command_invocation = Mock(
        side_effect=AssertionError("original SSM registration may restart during init")
    )
    fixture.state = state
    fixture.target = {"cluster_arn": fixture.plan.data["cluster_arn"]}
    fixture.selected = selected
    return fixture


async def dispatch(fixture):
    return await execute(
        fixture.provider,
        fixture.operation,
        fixture.target,
        fixture.plan,
        fixture.call,
        fixture.authorize,
        [fixture.instance],
    )


async def test_exact_join_records_success_only_after_verified_ready_node(command):
    fixture = command
    reference = await dispatch(fixture)
    assert fixture.state["sends"] == 1
    fixture.ssm.get_command_invocation.assert_not_called()
    assert fixture.state["contract"]["activation_id"] == ACTIVATION
    assert (
        fixture.state["contract"]["secret_parameter_name"]
        == fixture.selected["secret_ref"]
    )
    assert CODE not in canonical(fixture.state["contract"])
    fixture.provider.workspace.request.assert_awaited_with(
        fixture.operation, fixture.target, "GET", "/api/v1/nodes/" + MANAGED
    )
    async with fixture.domain.acquire() as connection:
        row = await connection.fetchrow("SELECT * FROM controller_node_commands")
        assert row["state"] == "succeeded" and row["reference"] == reference
        assert json.loads(row["result"])["managed_instance_id"] == MANAGED
        assert CODE not in str(dict(row))
    assert await dispatch(fixture) == reference
    assert fixture.state["sends"] == 1
    fixture.ssm.create_activation.assert_called_once()


async def test_node_command_facade_routes_original_remote_allocation(
    command, monkeypatch
):
    fixture = command
    preflight = AsyncMock()
    monkeypatch.setattr(node_command, "preflight", preflight)
    reference = await node_command.execute(
        fixture.provider,
        fixture.operation,
        fixture.target,
        fixture.plan,
        fixture.call,
        fixture.authorize,
    )
    preflight.assert_awaited_once_with(
        fixture.provider, fixture.operation, fixture.plan, fixture.authorize
    )
    assert reference.startswith("superplane-node-command:")
    assert fixture.state["sends"] == 1


async def test_wrong_node_refuses_success_and_does_not_resend(command):
    fixture = command
    response = fixture.provider.workspace.request.return_value
    wrong = response.json()
    wrong["spec"]["providerID"] = "eks-hybrid:///mi-2222222222"
    fixture.provider.workspace.request.return_value = httpx.Response(200, json=wrong)
    with pytest.raises(OperationRefused, match="node identity"):
        await dispatch(fixture)
    async with fixture.domain.acquire() as connection:
        row = await connection.fetchrow("SELECT * FROM controller_node_commands")
        assert row["command_id"] == COMMAND and row["result"] is None
    fixture.provider.workspace.request.return_value = response
    await dispatch(fixture)
    assert fixture.state["sends"] == 1


async def test_lost_send_response_never_resubmits(command):
    fixture = command
    fixture.state["lost"] = True
    with pytest.raises(TimeoutError, match="reply lost"):
        await dispatch(fixture)
    fixture.state["lost"] = False
    with pytest.raises(OperationRefused, match="never resubmit"):
        await dispatch(fixture)
    assert fixture.state["sends"] == 1


async def test_lost_send_response_recovers_only_original_command_handle(command):
    fixture = command
    fixture.state["lost"] = True
    with pytest.raises(TimeoutError):
        await dispatch(fixture)
    contract = fixture.state["contract"]
    from superplane_executor.node_command_plan import digest

    fixture.ssm.list_commands.return_value = {
        "Commands": [
            {
                "CommandId": COMMAND,
                "Comment": digest(contract),
                "DocumentName": DOCUMENTS["hybrid-bootstrap"][0],
                "DocumentVersion": "1",
                "InstanceIds": [fixture.instance["InstanceId"]],
                "RequestedDateTime": datetime.now(UTC),
            }
        ]
    }
    assert await dispatch(fixture)
    assert fixture.state["sends"] == 1
    fixture.ssm.create_activation.assert_called_once()


async def test_hybrid_join_identity_is_carried_to_placement_and_rejects_replacement(
    command,
):
    from superplane_executor.hybrid_nodes import enrich

    fixture = command
    await dispatch(fixture)
    instances = await enrich(
        fixture.provider,
        fixture.operation,
        fixture.target,
        fixture.plan,
        [fixture.instance],
        fixture.authorize,
    )
    assert instances[0]["InstanceId"] == fixture.instance["InstanceId"]
    assert instances[0]["SuperplaneHybridNode"]["managed_instance_id"] == MANAGED
    assert instances[0]["SuperplaneHybridNode"]["node_uid"] == "owned-node-uid"
    changed = fixture.provider.workspace.request.return_value.json()
    changed["metadata"]["uid"] = "replacement-node-uid"
    fixture.provider.workspace.request.return_value = httpx.Response(200, json=changed)
    with pytest.raises(OperationRefused, match="receipt changed"):
        await enrich(
            fixture.provider,
            fixture.operation,
            fixture.target,
            fixture.plan,
            [fixture.instance],
            fixture.authorize,
        )


async def test_hybrid_pod_placement_resolves_real_provider_inventory_to_original_ec2(
    command,
):
    from superplane_executor.provider import Provider

    fixture = command
    await dispatch(fixture)
    node = fixture.provider.workspace.request.return_value.json()
    fixture.target["cluster_id"] = "22222222-2222-4222-8222-222222222222"

    def kubernetes(operation, target, method, path, **kwargs):
        assert operation == fixture.operation and target == fixture.target
        assert method == "GET"
        if path == "/api/v1/nodes/" + MANAGED:
            return httpx.Response(200, json=node)
        assert path.startswith("/api/v1/nodes?labelSelector=")
        return httpx.Response(200, json={"items": [node]})

    fixture.provider.workspace.request.side_effect = kubernetes

    class Session:
        def client(self, service, **kwargs):
            if service == "ssm":
                assert kwargs["region_name"] == fixture.plan.cluster_region
                return fixture.ssm
            if service == "sts":
                return SimpleNamespace(
                    get_caller_identity=lambda: {
                        "Account": fixture.plan.data["provider_account_id"],
                        "Arn": f"arn:aws:sts::{fixture.plan.data['provider_account_id']}:assumed-role/worker/fixture",
                    }
                )
            assert (
                service == "ec2"
                and kwargs["region_name"] == fixture.instance["SuperplaneRegion"]
            )

            def paginator(name):
                assert name == "describe_instances"

                def pages(**arguments):
                    assert arguments["Filters"][0] == {
                        "Name": "tag:ray-cluster-name",
                        "Values": [fixture.plan.cloud_cluster_name],
                    }
                    return [{"Reservations": [{"Instances": [fixture.instance]}]}]

                return SimpleNamespace(paginate=pages)

            return SimpleNamespace(get_paginator=paginator)

    fixture.provider.session = Session()
    fixture.provider.session_for = Provider.session_for.__get__(fixture.provider)
    fixture.provider.instances = Provider.instances.__get__(fixture.provider)
    placement = await fixture.provider.verify_pod_allocation(
        fixture.operation,
        fixture.target,
        fixture.plan,
        {"metadata": {"uid": "original-pod"}, "spec": {"nodeName": MANAGED}},
        fixture.authorize,
    )
    assert placement[1:5] == (
        "original-pod",
        MANAGED,
        "owned-node-uid",
        "eks-hybrid:///us-west-2/approved/" + MANAGED,
    )
    assert placement[-3:] == (
        fixture.instance["SuperplaneRegion"],
        fixture.instance["Placement"]["AvailabilityZone"],
        fixture.instance["InstanceId"],
    )


async def test_hybrid_probe_targets_original_managed_instance_in_cluster_region(
    command,
):
    from harness_jobs.execution import record_intent
    from harness_jobs.execution_plan import admitted_steps, step_key
    from harness_jobs.store import _record
    from superplane_executor.node_command_inventory import require_completed
    from superplane_executor.node_runner import decode_contract, success_receipt

    fixture = command
    await dispatch(fixture)
    fixture.ssm.describe_images = Mock(
        side_effect=lambda **kwargs: {
            "Images": [
                {
                    "ImageId": kwargs["ImageIds"][0],
                    "OwnerId": fixture.plan.data["provider_account_id"],
                    "State": "available",
                    "Architecture": fixture.plan.node_bootstrap["runtime_manifest"][
                        "architecture"
                    ],
                    "Tags": [
                        {
                            "Key": "superplane-node-runtime-sha256",
                            "Value": fixture.plan.node_bootstrap["runtime_manifest"][
                                "artifact_sha256"
                            ],
                        }
                    ],
                }
            ]
        }
    )

    def document(Name, **kwargs):
        name = Name.rsplit("/", 1)[-1]
        expected = next(item for item in DOCUMENTS.values() if item[0] == name)
        return {
            "Name": name,
            "Owner": fixture.plan.data["provider_account_id"],
            "DocumentVersion": "1",
            "DocumentType": "Command",
            "Status": "Active",
            "HashType": "Sha256",
            "Hash": expected[1],
        }

    fixture.ssm.describe_document = Mock(
        side_effect=lambda **kwargs: {"Document": document(**kwargs)}
    )

    def get_document(**kwargs):
        value = document(**kwargs)
        plugin = next(
            item[2] for item in DOCUMENTS.values() if item[0] == value["Name"]
        )
        filename = (
            "hybrid-bootstrap-document-v2.json"
            if plugin == "hybrid-bootstrap"
            else plugin + "-document.json"
        )
        return {
            **value,
            "Content": (
                Path(__file__).parents[1] / "node-command" / filename
            ).read_text(),
        }

    fixture.ssm.get_document = Mock(side_effect=get_document)
    receipts = {}

    def send_probe(**kwargs):
        assert kwargs["InstanceIds"] == [MANAGED]
        assert (
            kwargs["DocumentName"]
            == f"arn:aws:ssm:{fixture.plan.cluster_region}:{fixture.plan.data['provider_account_id']}:document/SuperplaneNodeProbeV1"
        )
        contract = decode_contract(
            kwargs["Parameters"]["Contract"][0], "node-api-dns-tls"
        )
        assert contract["instance_id"] == fixture.instance["InstanceId"]
        assert contract["region"] == fixture.instance["SuperplaneRegion"]
        receipts["contract"] = contract
        return {"Command": {"CommandId": COMMAND}}

    fixture.ssm.send_command = Mock(side_effect=send_probe)

    def invocation(**kwargs):
        assert kwargs == {
            "CommandId": COMMAND,
            "InstanceId": MANAGED,
            "PluginName": "probe",
        }
        contract = receipts["contract"]
        proof = {
            "version": 1,
            "nonce": contract["nonce"],
            "source": "node",
            "url": contract["endpoint"],
            "addresses": ["10.0.0.10"],
            "responses": [{"address": "10.0.0.10", "status": 403}],
            "tls_verified": True,
        }
        return {
            **kwargs,
            "DocumentName": "SuperplaneNodeProbeV1",
            "DocumentVersion": "1",
            "Status": "Success",
            "StatusDetails": "Success",
            "ResponseCode": 0,
            "StandardErrorContent": "",
            "StandardOutputContent": canonical(success_receipt(contract, proof)),
        }

    fixture.ssm.get_command_invocation = Mock(side_effect=invocation)
    async with fixture.provider.execution_pool.acquire() as connection:
        record = _record(
            await connection.fetchrow(
                "SELECT * FROM harness_operations WHERE operation_id=$1",
                fixture.operation.grant.lease.operation_id,
            )
        )
        step = next(
            step
            for step in admitted_steps(record)
            if step.operation_kind == "run-node-probe"
        )
        call = await record_intent(
            connection,
            fixture.operation.grant.lease,
            idempotency_key=step_key(record, step),
            provider="aws",
            operation_kind="run-node-probe",
            target=fixture.plan.cluster_name,
        )
    await node_command.execute(
        fixture.provider,
        fixture.operation,
        fixture.target,
        fixture.plan,
        call,
        fixture.authorize,
    )
    await require_completed(
        fixture.provider,
        fixture.operation,
        fixture.plan,
        fixture.authorize,
        target=fixture.target,
    )
    fixture.ssm.send_command.assert_called_once()


@pytest.mark.parametrize("lost_reply", [False, True])
async def test_hybrid_cleanup_resumes_exact_owned_dependencies_after_response_loss(
    command, lost_reply
):
    from superplane_executor.hybrid_inventory import cleanup, discover, inventory, rows

    fixture = command
    await dispatch(fixture)
    original_info = fixture.ssm.describe_instance_information.side_effect
    state = {"managed": True, "secret": True, "lost_reply": lost_reply}
    original_parameters = fixture.ssm.describe_parameters.return_value
    fixture.ssm.describe_parameters.side_effect = lambda **kwargs: (
        original_parameters if state["secret"] else {"Parameters": []}
    )
    fixture.ssm.describe_instance_information.side_effect = lambda **kwargs: (
        original_info(**kwargs) if state["managed"] else {"InstanceInformationList": []}
    )
    fixture.ssm.describe_instances = Mock(
        return_value={
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": fixture.instance["InstanceId"],
                            "State": {"Name": "terminated"},
                        }
                    ]
                }
            ]
        }
    )

    def delete_activation(**kwargs):
        assert kwargs == {"ActivationId": ACTIVATION}
        fixture.state["created"] = False
        if state["lost_reply"]:
            state["lost_reply"] = False
            raise TimeoutError("fixture lost delete reply")

    def deregister(**kwargs):
        assert kwargs == {"InstanceId": MANAGED}
        state["managed"] = False

    def delete_parameter(**kwargs):
        assert kwargs == {"Name": fixture.selected["secret_ref"]}
        state["secret"] = False

    fixture.ssm.delete_activation = Mock(side_effect=delete_activation)
    fixture.ssm.deregister_managed_instance = Mock(side_effect=deregister)
    fixture.ssm.delete_parameter = Mock(side_effect=delete_parameter)
    references = await discover(fixture.provider, fixture.operation)
    assert len(references) == 1
    async with fixture.provider.execution_pool.acquire() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_allocation_resource WHERE kind='hybrid_activation'"
            )
            == 1
        )
    if lost_reply:
        with pytest.raises(TimeoutError, match="lost delete reply"):
            await cleanup(
                fixture.provider, fixture.operation, fixture.plan, fixture.authorize
            )
    await cleanup(fixture.provider, fixture.operation, fixture.plan, fixture.authorize)
    await cleanup(fixture.provider, fixture.operation, fixture.plan, fixture.authorize)
    fixture.ssm.delete_activation.assert_called_once_with(ActivationId=ACTIVATION)
    fixture.ssm.deregister_managed_instance.assert_called_once_with(InstanceId=MANAGED)
    fixture.ssm.delete_parameter.assert_called_once_with(
        Name=fixture.selected["secret_ref"]
    )
    [row] = await rows(fixture.provider, fixture.operation)
    assert row["state"] == "cleaned"
    _, _, activation, managed, secret = await inventory(
        fixture.provider, fixture.operation, fixture.plan, row, fixture.authorize
    )
    assert (activation, managed, secret) == (False, [], False)


@pytest.mark.parametrize("hold_lock", [False, True])
async def test_hybrid_cleanup_refuses_live_compute_or_concurrent_owner(
    command, hold_lock
):
    from superplane_executor.hybrid_inventory import cleanup, rows

    fixture = command
    await dispatch(fixture)
    fixture.ssm.describe_instances = Mock(
        return_value={
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": fixture.instance["InstanceId"],
                            "State": {"Name": "running"},
                        }
                    ]
                }
            ]
        }
    )
    fixture.ssm.delete_activation = Mock()
    fixture.ssm.deregister_managed_instance = Mock()
    fixture.ssm.delete_parameter = Mock()
    [row] = await rows(fixture.provider, fixture.operation)
    key = int.from_bytes(
        hashlib.sha256(row["reference"].encode()).digest()[:8], "big", signed=True
    )
    async with fixture.domain.acquire() as connection:
        if hold_lock:
            assert await connection.fetchval(
                "SELECT pg_try_advisory_lock($1::bigint)", key
            )
        try:
            with pytest.raises(
                OperationRefused,
                match="already in progress" if hold_lock else "EC2 termination",
            ):
                await cleanup(
                    fixture.provider, fixture.operation, fixture.plan, fixture.authorize
                )
        finally:
            if hold_lock:
                await connection.execute("SELECT pg_advisory_unlock($1::bigint)", key)
    fixture.ssm.delete_activation.assert_not_called()
    fixture.ssm.deregister_managed_instance.assert_not_called()
    fixture.ssm.delete_parameter.assert_not_called()
