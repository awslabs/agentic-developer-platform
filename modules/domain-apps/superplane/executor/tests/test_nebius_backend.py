import copy
import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from harness_jobs.identity import OperationRefused

from superplane_executor.nebius_backend import NebiusBackend, SCRIPT_DIGESTS
from superplane_executor.skypilot import SkyPilot

SELECTED = {
    "provider": "nebius",
    "credential_id": "11111111-1111-4111-8111-111111111111",
    "tenant_id": "tenant-" + "a" * 20,
    "project_id": "project-" + "b" * 20,
    "region": "eu-north1",
}
INSTANCE = "computeinstance-" + "c" * 20
DISK = "computedisk-" + "d" * 20


def scope():
    value = {
        "org_id": "example-org",
        "workspace_id": "22222222-2222-4222-8222-222222222222",
        "allocation_id": "33333333-3333-4333-8333-333333333333",
        "operation_id": "44444444-4444-4444-8444-444444444444",
    }
    value["cluster_name"] = (
        "sp-"
        + hashlib.sha256(
            json.dumps(
                [value["org_id"], value["workspace_id"], value["allocation_id"]]
            ).encode()
        ).hexdigest()[:32]
    )
    return value


def observation():
    selected = scope()
    name = selected["cluster_name"] + "-abcd-head"
    return {
        **SELECTED,
        "operation_id": selected["operation_id"],
        "cluster_name": selected["cluster_name"],
        "cloud_cluster_name": selected["cluster_name"],
        "complete": True,
        "ownership_basis": "exact-allocation-cloud-name",
        "instances": [
            {
                "id": INSTANCE,
                "name": name,
                "parent_id": SELECTED["project_id"],
                "state": "RUNNING",
                "addresses": ["192.0.2.2"],
                "disk_ids": [DISK],
                "gpu_cluster_id": "",
                "security_group_ids": [],
            }
        ],
        "disks": [
            {
                "id": DISK,
                "name": "disk-" + name,
                "parent_id": SELECTED["project_id"],
                "state": "READY",
                "read_write_attachment": INSTANCE,
                "read_only_attachments": [],
            }
        ],
        "absent_instance_ids": [],
        "absent_disk_ids": [],
        "gpu_clusters": [],
        "security_groups": [],
        "absent_gpu_cluster_ids": [],
        "absent_security_group_ids": [],
    }


class Transport:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    async def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        value = next(self.responses)
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(json=lambda: copy.deepcopy(value))


def identity():
    return {**SELECTED, "configured": True}


async def authorize():
    pass


@pytest.mark.parametrize(
    "field,value",
    [
        ("credential_id", "55555555-5555-4555-8555-555555555555"),
        ("tenant_id", "tenant-" + "e" * 20),
        ("project_id", "project-" + "e" * 20),
        ("region", "us-central1"),
        ("provider", "aws"),
        ("configured", False),
    ],
)
async def test_identity_requires_exact_current_descriptor(field, value):
    backend = NebiusBackend(
        Transport([{**identity(), field: value}]), SELECTED, authorize
    )
    with pytest.raises(OperationRefused):
        await backend.identity()


async def test_identity_has_no_invented_owner_attestation():
    backend = NebiusBackend(
        Transport([{**identity(), "owner_user_id": "untrusted"}]), SELECTED, authorize
    )
    with pytest.raises(OperationRefused):
        await backend.identity()


async def test_current_authority_checked_before_every_request():
    transport = Transport([identity(), observation()])
    calls = []

    async def current():
        calls.append(True)
        if len(calls) == 2:
            raise OperationRefused("revoked")

    backend = NebiusBackend(transport, SELECTED, current)
    await backend.identity()
    with pytest.raises(OperationRefused, match="revoked"):
        await backend.inventory(scope())
    assert len(calls) == 2 and len(transport.calls) == 1


async def test_inventory_retains_exact_ids_across_absence():
    current = observation()
    absent = {
        **current,
        "instances": [],
        "disks": [],
        "absent_instance_ids": [INSTANCE],
        "absent_disk_ids": [DISK],
    }
    transport = Transport([current, absent, absent])
    backend = NebiusBackend(transport, SELECTED, authorize)
    first = await backend.inventory(scope())
    second = await backend.inventory(scope(), first["retention"])
    third = await backend.inventory(scope(), second["retention"])
    assert first["retention"] == second["retention"] == third["retention"]
    body = transport.calls[1][2]["json"]
    assert body["instance_ids"] == [INSTANCE] and body["disk_ids"] == [DISK]
    assert body["cloud_cluster_name"] == scope()["cluster_name"]
    assert second["observation"]["complete"] is True


@pytest.mark.parametrize(
    "change",
    [
        "incomplete",
        "wrong-operation",
        "wrong-cloud-name",
        "duplicate-instance",
        "missing-disk",
        "wrong-parent",
        "wrong-name",
        "wrong-ip",
        "invented-absence",
    ],
)
async def test_inventory_refuses_incomplete_or_wrong_identity(change):
    value = observation()
    if change == "incomplete":
        value["complete"] = False
    if change == "wrong-operation":
        value["operation_id"] = "55555555-5555-4555-8555-555555555555"
    if change == "wrong-cloud-name":
        value["cloud_cluster_name"] = "unrelated"
    if change == "duplicate-instance":
        value["instances"] *= 2
    if change == "missing-disk":
        value["disks"] = []
    if change == "wrong-parent":
        value["instances"][0]["parent_id"] = "project-" + "e" * 20
    if change == "wrong-name":
        value["instances"][0]["name"] = "unrelated"
    if change == "wrong-ip":
        value["instances"][0]["addresses"] = ["not-an-ip"]
    if change == "invented-absence":
        value["absent_instance_ids"] = [INSTANCE]
    backend = NebiusBackend(Transport([value]), SELECTED, authorize)
    with pytest.raises(OperationRefused):
        await backend.inventory(scope())


async def test_retention_cannot_cross_workspace_or_provider_binding():
    backend = NebiusBackend(Transport([observation()]), SELECTED, authorize)
    retention = (await backend.inventory(scope()))["retention"]
    retention["binding"]["project_id"] = "project-" + "e" * 20
    transport = Transport([])
    backend = NebiusBackend(transport, SELECTED, authorize)
    with pytest.raises(OperationRefused):
        await backend.inventory(scope(), retention)
    assert not transport.calls


async def test_missing_known_id_absence_is_not_cleanup_proof():
    backend = NebiusBackend(Transport([observation()]), SELECTED, authorize)
    retention = (await backend.inventory(scope()))["retention"]
    bad = {**observation(), "instances": [], "disks": []}
    backend = NebiusBackend(Transport([bad]), SELECTED, authorize)
    with pytest.raises(OperationRefused):
        await backend.inventory(scope(), retention)


def join_input():
    return {
        "operation_id": scope()["operation_id"],
        "action": "join",
        "gateway_node_ip": "10.0.0.8",
        "gateway_vpc_cidr": "10.0.0.0/24",
        "network_mode": "wireguard-dnat",
        "eks_remote_node_cidrs": ["10.1.0.0/16"],
        "region": "us-east-1",
        "cluster_name": "example-eks",
        "activation_id": "55555555-5555-4555-8555-555555555555",
        "activation_code": "private-activation-example",
        "nodeadm_sha256": "a" * 64,
        "expected_gpus": 1,
        "nodeadm_validation_skips": ["cni-validation", "node-ip-validation"],
    }


def joined():
    return {
        "operation_id": scope()["operation_id"],
        "instance_id": INSTANCE,
        "script": "hybrid_node",
        "script_sha256": SCRIPT_DIGESTS["hybrid_node"],
        "result": {
            "status": "joined",
            "managed_node_id": "mi-" + "0" * 17,
            "workload_verified": False,
        },
    }


REQUEST_ID = "88888888-8888-4888-8888-888888888888"
DEADLINE = int(time.time()) + 600


def public_handle():
    return NebiusBackend(Transport([]), SELECTED, authorize).hybrid_handle(
        scope(), INSTANCE, "hybrid_node", "join", REQUEST_ID, DEADLINE
    )


async def test_hybrid_submit_returns_persistable_handle_within_api_timeout():
    handle = public_handle()
    transport = Transport([handle])
    backend = NebiusBackend(transport, SELECTED, authorize)
    result = await backend.submit_hybrid_action(
        scope(),
        INSTANCE,
        "hybrid_node",
        join_input(),
        request_id=REQUEST_ID,
        deadline=DEADLINE,
    )
    method, path, options = transport.calls[-1]
    assert (method, path) == ("POST", "/internal/nebius/hybrid-action")
    assert options["timeout"] == 20
    assert options["json"]["script_sha256"] == SCRIPT_DIGESTS["hybrid_node"]
    assert options["json"]["input"]["activation_code"] == "private-activation-example"
    assert result == handle and "private-activation-example" not in json.dumps(result)
    assert "env_vars" not in options["json"] and "command" not in options["json"]


@pytest.mark.parametrize("change", ["script", "operation", "command", "gateway-role"])
async def test_hybrid_step_refuses_unsupported_input_before_requests(change):
    transport = Transport([])
    backend = NebiusBackend(transport, SELECTED, authorize)
    payload = join_input()
    script = "hybrid_node"
    if change == "script":
        script = "arbitrary_command"
    if change == "operation":
        payload["operation_id"] = "66666666-6666-4666-8666-666666666666"
    if change == "command":
        payload["command"] = "arbitrary"
    if change == "gateway-role":
        script = "hybrid_wireguard"
        payload = {
            "operation_id": scope()["operation_id"],
            "role": "gateway",
            "action": "remove",
        }
    with pytest.raises(OperationRefused):
        await backend.submit_hybrid_action(
            scope(), INSTANCE, script, payload, request_id=REQUEST_ID, deadline=DEADLINE
        )
    assert not transport.calls


@pytest.mark.parametrize(
    "change", ["wrong-instance", "wrong-digest", "secret-output", "workload-claim"]
)
async def test_hybrid_step_rejects_wrong_or_nonpublic_results(change):
    result = joined()
    if change == "wrong-instance":
        result["instance_id"] = "computeinstance-" + "e" * 20
    if change == "wrong-digest":
        result["script_sha256"] = "0" * 64
    if change == "secret-output":
        result["result"]["activation_code"] = "private"
    if change == "workload-claim":
        result["result"]["workload_verified"] = True
    handle = public_handle()
    backend = NebiusBackend(
        Transport([{"handle": handle, "status": "SUCCEEDED", "result": result}]),
        SELECTED,
        authorize,
    )
    with pytest.raises(OperationRefused):
        await backend.hybrid_action_status(handle)


async def test_real_transport_refreshes_token_and_never_retries_timeout(tmp_path):
    token = tmp_path / "token"
    token.write_text("first-service-token")
    seen = []
    auth = []

    def backend(request):
        seen.append(request)
        if request.url.path.endswith("/identity"):
            return httpx.Response(200, json=identity())
        raise httpx.ReadTimeout("private response content", request=request)

    async def current():
        auth.append(True)
        if len(auth) == 2:
            token.write_text("rotated-service-token")

    async with httpx.AsyncClient(transport=httpx.MockTransport(backend)) as http:
        sky = SkyPilot("https://sky.example.invalid", token, http)
        client = NebiusBackend(sky, SELECTED, current)
        with pytest.raises(
            OperationRefused, match="SkyPilot response unavailable or refused"
        ) as error:
            await client.identity()
            await client.submit_hybrid_action(
                scope(),
                INSTANCE,
                "hybrid_node",
                join_input(),
                request_id=REQUEST_ID,
                deadline=DEADLINE,
            )
    assert len(seen) == 2
    assert seen[0].headers["Authorization"] == "Bearer first-service-token"
    assert seen[1].headers["Authorization"] == "Bearer rotated-service-token"
    assert "private" not in str(error.value)


def test_script_digests_match_packaged_backend():
    manifest = (
        Path(__file__).resolve().parents[2] / "images/skypilot/hybrid/manifest.json"
    )
    assert SCRIPT_DIGESTS == json.loads(manifest.read_text())


async def test_new_cleanup_operation_reuses_allocation_ids_under_current_authority():
    backend = NebiusBackend(Transport([observation()]), SELECTED, authorize)
    retained = (await backend.inventory(scope()))["retention"]
    cleanup_scope = scope()
    cleanup_scope["operation_id"] = "77777777-7777-4777-8777-777777777777"
    absent = {
        **observation(),
        "operation_id": cleanup_scope["operation_id"],
        "instances": [],
        "disks": [],
        "absent_instance_ids": [INSTANCE],
        "absent_disk_ids": [DISK],
    }
    calls = []

    async def current_cleanup():
        calls.append(True)

    backend = NebiusBackend(Transport([absent]), SELECTED, current_cleanup)
    result = await backend.inventory(cleanup_scope, retained)
    assert result["retention"] == retained
    assert result["observation"]["operation_id"] == cleanup_scope["operation_id"]
    assert len(calls) == 1


async def test_retention_cannot_cross_allocation_before_any_request():
    backend = NebiusBackend(Transport([observation()]), SELECTED, authorize)
    retained = (await backend.inventory(scope()))["retention"]
    altered = scope()
    altered["allocation_id"] = "77777777-7777-4777-8777-777777777777"
    altered["cluster_name"] = (
        "sp-"
        + hashlib.sha256(
            json.dumps(
                [altered["org_id"], altered["workspace_id"], altered["allocation_id"]]
            ).encode()
        ).hexdigest()[:32]
    )
    transport = Transport([])
    backend = NebiusBackend(transport, SELECTED, authorize)
    with pytest.raises(OperationRefused):
        await backend.inventory(altered, retained)
    assert not transport.calls


async def test_original_async_status_poll_uses_current_authorization_and_public_result():
    handle = public_handle()
    pending = {"handle": handle, "status": "RUNNING", "result": None}
    done = {"handle": handle, "status": "SUCCEEDED", "result": joined()}
    transport = Transport([pending, done])
    calls = []

    async def current():
        calls.append(True)

    backend = NebiusBackend(transport, SELECTED, current)
    assert (await backend.hybrid_action_status(handle))["status"] == "RUNNING"
    assert (await backend.hybrid_action_status(handle))["result"] == joined()
    assert len(calls) == 2
    assert all(
        path == "/internal/nebius/hybrid-action-status" and kwargs["timeout"] == 20
        for _, path, kwargs in transport.calls
    )


@pytest.mark.parametrize("delta", [-1, 901])
def test_hybrid_handle_refuses_unapproved_deadline_window(delta):
    backend = NebiusBackend(Transport([]), SELECTED, authorize)
    with pytest.raises(OperationRefused):
        backend.hybrid_handle(
            scope(),
            INSTANCE,
            "hybrid_node",
            "join",
            REQUEST_ID,
            int(time.time()) + delta,
        )


async def test_inventory_retains_and_observes_gpu_cluster_and_security_group_absence():
    value = observation()
    gpu = "computegpucluster-" + "e" * 20
    sg = "vpcsecuritygroup-" + "f" * 20
    value["instances"][0].update(gpu_cluster_id=gpu, security_group_ids=[sg])
    value["gpu_clusters"] = [
        {
            "id": gpu,
            "name": value["cloud_cluster_name"],
            "parent_id": SELECTED["project_id"],
            "instance_ids": [INSTANCE],
            "reconciling": False,
        }
    ]
    value["security_groups"] = [
        {
            "id": sg,
            "name": "sky-sg-" + value["cloud_cluster_name"],
            "parent_id": SELECTED["project_id"],
            "state": "READY",
        }
    ]
    empty = {
        **value,
        "instances": [],
        "disks": [],
        "gpu_clusters": [],
        "security_groups": [],
        "absent_instance_ids": [INSTANCE],
        "absent_disk_ids": [DISK],
        "absent_gpu_cluster_ids": [gpu],
        "absent_security_group_ids": [sg],
    }
    transport = Transport([value, empty])
    backend = NebiusBackend(transport, SELECTED, authorize)
    result = await backend.inventory(scope())
    gone = await backend.inventory(scope(), result["retention"])
    assert gone["retention"]["gpu_cluster_ids"] == [gpu]
    assert gone["retention"]["security_group_ids"] == [sg]
    assert gone["observation"]["absent_security_group_ids"] == [sg]
    incomplete = {**empty, "absent_security_group_ids": []}
    backend = NebiusBackend(Transport([incomplete]), SELECTED, authorize)
    with pytest.raises(OperationRefused):
        await backend.inventory(scope(), gone["retention"])


async def test_client_and_plugin_queue_contract_round_trip(monkeypatch):
    """Compose both reviewed modules with an in-memory stand-in for SkyPilot DB."""
    import importlib.util
    import sys
    from types import ModuleType
    from pydantic import BaseModel

    plugins = ModuleType("sky.server.plugins")
    plugins.BasePlugin = type("BasePlugin", (), {})
    plugins.PluginContext = SimpleNamespace(UVICORN="uvicorn")
    payloads = ModuleType("sky.server.requests.payloads")
    payloads.RequestBody = BaseModel
    for name, value in {
        "sky": ModuleType("sky"),
        "sky.server": ModuleType("sky.server"),
        "sky.server.plugins": plugins,
        "sky.server.requests": ModuleType("sky.server.requests"),
        "sky.server.requests.payloads": payloads,
        "sky.server.constants": SimpleNamespace(REQUEST_NAME_PREFIX="sky."),
    }.items():
        monkeypatch.setitem(sys.modules, name, value)
    source = Path(__file__).resolve().parents[2] / "images/skypilot/nebius_backend.py"
    spec = importlib.util.spec_from_file_location("composed_nebius_plugin", source)
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, plugin)
    spec.loader.exec_module(plugin)
    monkeypatch.setattr(
        plugin,
        "selected_connection",
        lambda: {k: SELECTED[k] for k in ("credential_id", "tenant_id", "project_id")},
    )
    monkeypatch.setattr(plugin, "wrapping_key", lambda: b"x" * 32)
    monkeypatch.setattr(plugin, "Provider", lambda: SimpleNamespace(identity=identity))
    monkeypatch.setattr(plugin, "hybrid_action", lambda value, deadline: joined())
    records = {}

    async def get(request_id):
        return records.get(request_id)

    async def schedule(request_id, **kwargs):
        records[request_id] = SimpleNamespace(
            name="sky.adp.nebius.hybrid",
            request_body=kwargs["request_body"],
            cluster_name=scope()["cluster_name"],
            should_retry=False,
            status=SimpleNamespace(value="PENDING"),
            return_value=None,
            entrypoint=kwargs["func"],
        )

    monkeypatch.setitem(
        sys.modules,
        "sky.server.requests.requests",
        SimpleNamespace(
            get_request_async=get, ScheduleType=SimpleNamespace(LONG="long")
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "sky.server.requests.executor",
        SimpleNamespace(schedule_request_async=schedule),
    )

    class Bridge:
        async def request(self, method, path, **kwargs):
            assert kwargs["timeout"] == 20
            if path.endswith("/hybrid-action"):
                result = await plugin.submit_hybrid_request(
                    kwargs["json"],
                    SimpleNamespace(state=SimpleNamespace(auth_user=None)),
                )
            else:
                result = await plugin.hybrid_request_status(kwargs["json"])
            return SimpleNamespace(json=lambda: json.loads(json.dumps(result)))

    backend = NebiusBackend(Bridge(), SELECTED, authorize)
    handle = backend.hybrid_handle(
        scope(), INSTANCE, "hybrid_node", "join", REQUEST_ID, DEADLINE
    )
    assert (
        await backend.submit_hybrid_action(
            scope(),
            INSTANCE,
            "hybrid_node",
            join_input(),
            request_id=REQUEST_ID,
            deadline=DEADLINE,
        )
        == handle
    )
    assert (await backend.hybrid_action_status(handle))["status"] == "PENDING"
    record = records[REQUEST_ID]
    assert "private-activation-example" not in record.request_body.model_dump_json()
    record.return_value = record.entrypoint(**record.request_body.to_kwargs())
    record.status.value = "SUCCEEDED"
    assert (await backend.hybrid_action_status(handle))["result"] == joined()


@pytest.mark.parametrize("change", [None, "binding", "uuid", "digest", "deadline"])
def test_historical_handle_validation_never_relaxes_execution(change):
    handle = public_handle()
    handle["script_sha256"] = "0" * 64
    handle["deadline"] = 1
    backend = NebiusBackend(Transport([]), SELECTED, authorize)
    if change == "binding":
        handle["binding"] = {**handle["binding"], "project_id": "other"}
    elif change == "uuid":
        handle["request_id"] = "not-a-request-id"
    elif change == "digest":
        handle["script_sha256"] = "not-a-digest"
    elif change == "deadline":
        handle["deadline"] = int(time.time()) + 600
    with pytest.raises(OperationRefused):
        backend._handle(handle)
    if change is None:
        backend._handle(handle, historical_read=True)
    else:
        with pytest.raises(OperationRefused):
            backend._handle(handle, historical_read=True)
