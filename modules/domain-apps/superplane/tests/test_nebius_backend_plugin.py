"""Boundaries of the existing-backend Nebius plugin; no provider writes."""

import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time
import pickle
from types import ModuleType, SimpleNamespace as NS

import pytest

MODULE = Path(__file__).resolve().parents[1]
SOURCE = MODULE / "images/skypilot/nebius_backend.py"


@pytest.fixture
def plugin(monkeypatch):
    sky = ModuleType("sky")
    plugins = ModuleType("sky.server.plugins")
    plugins.BasePlugin = type("BasePlugin", (), {})
    plugins.PluginContext = NS(UVICORN="uvicorn")
    monkeypatch.setitem(sys.modules, "sky", sky)
    monkeypatch.setitem(sys.modules, "sky.server", ModuleType("sky.server"))
    monkeypatch.setitem(sys.modules, "sky.server.plugins", plugins)
    from pydantic import BaseModel

    payloads = ModuleType("sky.server.requests.payloads")
    payloads.RequestBody = BaseModel
    monkeypatch.setitem(
        sys.modules, "sky.server.requests", ModuleType("sky.server.requests")
    )
    monkeypatch.setitem(sys.modules, "sky.server.requests.payloads", payloads)
    monkeypatch.setitem(
        sys.modules, "sky.server.constants", NS(REQUEST_NAME_PREFIX="sky.")
    )
    spec = importlib.util.spec_from_file_location("test_nebius_backend", SOURCE)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "test_nebius_backend", module)
    spec.loader.exec_module(module)
    return module


def selection():
    value = {
        "org_id": "example-org",
        "workspace_id": "11111111-1111-4111-8111-111111111111",
        "allocation_id": "22222222-2222-4222-8222-222222222222",
        "operation_id": "33333333-3333-4333-8333-333333333333",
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


PROJECT = "project-" + "a" * 20
INSTANCE = "computeinstance-" + "b" * 20
DISK = "computedisk-" + "c" * 20


def resources(name):
    instance_name = name + "-abcd-head"
    instance = NS(
        metadata=NS(id=INSTANCE, name=instance_name, parent_id=PROJECT),
        spec=NS(gpu_cluster=None, network_interfaces=[]),
        status=NS(
            state=NS(name="RUNNING"),
            network_interfaces=[
                NS(
                    ip_address=NS(address="10.0.0.2/24"),
                    public_ip_address=NS(address="192.0.2.2/32"),
                )
            ],
            disk_attachments=[NS(id=DISK)],
        ),
    )
    disk = NS(
        metadata=NS(id=DISK, name="disk-" + instance_name, parent_id=PROJECT),
        status=NS(
            state=NS(name="READY"),
            read_write_attachment=INSTANCE,
            read_only_attachments=[],
        ),
    )
    return instance, disk


class FakeProvider:
    def __init__(self, instances=(), disks=()):
        self.items = {"Instance": list(instances), "Disk": list(disks)}

    def identity(self):
        return {
            "credential_id": "44444444-4444-4444-8444-444444444444",
            "tenant_id": "tenant-" + "d" * 20,
            "project_id": PROJECT,
            "region": "eu-north1",
        }

    def list_all(self, kind):
        return self.items.get(kind, [])


def handle(name):
    return NS(cluster_name_on_cloud=name, launched_resources=NS(region="eu-north1"))


def test_scope_binds_allocation_separately_from_operation(plugin):
    value = selection()
    assert plugin.scope(value) == value["cluster_name"]
    value["operation_id"] = "55555555-5555-4555-8555-555555555555"
    assert plugin.scope(value) == value["cluster_name"]
    value["allocation_id"] = "66666666-6666-4666-8666-666666666666"
    with pytest.raises(plugin.Refusal):
        plugin.scope(value)


def test_inventory_current_ids_and_disks(plugin):
    value = selection()
    instance, disk = resources(value["cluster_name"])
    result = plugin.inventory(
        value, FakeProvider([instance], [disk]), handle(value["cluster_name"])
    )
    assert result["complete"] is True
    assert result["instances"][0]["disk_ids"] == [DISK]
    assert result["instances"][0]["addresses"] == ["10.0.0.2", "192.0.2.2"]
    assert result["disks"][0]["read_write_attachment"] == INSTANCE


def test_cleanup_requires_full_inventory_and_known_identity(plugin, monkeypatch):
    value = selection()
    value.update(
        cloud_cluster_name=value["cluster_name"],
        instance_ids=[INSTANCE],
        disk_ids=[DISK],
    )
    monkeypatch.setattr(plugin, "handle_for", lambda name: None)
    result = plugin.inventory(value, FakeProvider())
    assert result["absent_instance_ids"] == [INSTANCE]
    assert result["absent_disk_ids"] == [DISK]
    instance, disk = resources("unrelated")
    with pytest.raises(plugin.Refusal):
        plugin.inventory(value, FakeProvider([instance], [disk]))


def test_missing_attached_disk_is_not_complete(plugin):
    value = selection()
    instance, _ = resources(value["cluster_name"])
    with pytest.raises(plugin.Refusal):
        plugin.inventory(value, FakeProvider([instance]), handle(value["cluster_name"]))


def test_pagination_collects_every_page_and_rejects_repeated_token(plugin):
    provider = object.__new__(plugin.Provider)
    provider.selected = {"project_id": PROJECT}
    provider.sdk = object()
    items = [NS(metadata=NS(parent_id=PROJECT)), NS(metadata=NS(parent_id=PROJECT))]
    pages = iter(
        [
            NS(items=[items[0]], next_page_token="next"),
            NS(items=[items[1]], next_page_token=""),
        ]
    )
    service = NS(list=lambda request, timeout: next(pages))
    provider.api = NS(
        compute=lambda: NS(
            InstanceServiceClient=lambda sdk: service,
            ListInstancesRequest=lambda **kw: kw,
        ),
        sync_call=lambda value: value,
        READ_TIMEOUT=5,
    )
    assert provider.list_all("Instance") == items
    pages = iter(
        [NS(items=[], next_page_token="same"), NS(items=[], next_page_token="same")]
    )
    with pytest.raises(plugin.Refusal):
        provider.list_all("Instance")


def action():
    value = selection()
    value.update(
        instance_id=INSTANCE,
        script="hybrid_node",
        script_sha256=json.loads((SOURCE.parent / "hybrid/manifest.json").read_text())[
            "hybrid_node"
        ],
    )
    value["input"] = {
        "operation_id": value["operation_id"],
        "action": "join",
        "gateway_node_ip": "10.0.0.8",
        "gateway_vpc_cidr": "10.0.0.0/24",
        "network_mode": "wireguard-dnat",
        "eks_remote_node_cidrs": ["10.1.0.0/16"],
        "region": "us-east-1",
        "cluster_name": "example-eks",
        "activation_id": "77777777-7777-4777-8777-777777777777",
        "activation_code": "private-activation-test-value",
        "nodeadm_sha256": "a" * 64,
        "expected_gpus": 1,
        "nodeadm_validation_skips": ["cni-validation", "node-ip-validation"],
    }
    return value


def test_scripts_are_fixed_and_private_fields_cannot_choose_commands(plugin):
    value = action()
    code, payload = plugin.script_input(value)
    assert code == (SOURCE.parent / "hybrid/hybrid_node.py").read_bytes()
    assert payload["activation_code"] == "private-activation-test-value"
    value["input"]["command"] = "arbitrary"
    with pytest.raises(plugin.Refusal):
        plugin.script_input(value)
    del value["input"]["command"]
    value["script_sha256"] = "0" * 64
    with pytest.raises(plugin.Refusal):
        plugin.script_input(value)


@pytest.fixture
def hybrid_transport(plugin, monkeypatch):
    node = NS(instance_id=INSTANCE)

    class Runner:
        ip = "192.0.2.2"
        enable_interactive_auth = False
        _ssh_proxy_command = None
        _ssh_proxy_jump = None
        _docker_ssh_proxy_command = None

        def ssh_base_command(self, **kwargs):
            return ["ssh", "-i", "/backend-only/key", "sky@192.0.2.2"]

    runner = Runner()
    info = NS(
        provider_name="nebius",
        get_head_instance=lambda: node,
        get_worker_instances=lambda: [],
    )
    h = NS(cached_cluster_info=info, get_command_runners=lambda **kw: [runner])
    monkeypatch.setattr(plugin, "handle_for", lambda name: h)
    monkeypatch.setattr(
        plugin,
        "inventory",
        lambda *a, **kw: {
            "instances": [
                {"id": INSTANCE, "state": "RUNNING", "addresses": ["192.0.2.2"]}
            ]
        },
    )
    commands = ModuleType("sky.utils.command_runner")
    commands.SSHCommandRunner = Runner
    commands.SshMode = NS(NON_INTERACTIVE="non-interactive")
    monkeypatch.setitem(sys.modules, "sky.utils", ModuleType("sky.utils"))
    monkeypatch.setitem(sys.modules, "sky.utils.command_runner", commands)


def test_private_activation_only_travels_stdin(plugin, monkeypatch, hybrid_transport):
    value = action()
    observed = {}

    def run(argv, **kwargs):
        observed.update(argv=argv, **kwargs)
        return NS(
            returncode=0,
            stdout=b'{"status":"joined","managed_node_id":"mi-00000000000000000","workload_verified":false}',
        )

    monkeypatch.setattr(plugin.subprocess, "run", run)
    result = plugin.hybrid_action(value, int(time.time()) + 300)
    assert "private-activation-test-value" not in json.dumps(observed["argv"])
    assert (
        json.loads(observed["input"])["activation_code"]
        == "private-activation-test-value"
    )
    assert observed.get("shell", False) is False
    assert observed["stderr"] == plugin.subprocess.DEVNULL
    assert result["instance_id"] == INSTANCE


@pytest.mark.parametrize(
    "exit_code,stage,code",
    [
        (80, "setup", "deadline_exceeded"),
        (81, "setup", "marker_rejected"),
        (82, "script", "execution_failed"),
        (124, "execution", "deadline_exceeded"),
        (137, "execution", "killed"),
        (255, "ssh", "transport_failed"),
        (1, "remote", "process_failed"),
        (-15, "remote", "process_failed"),
    ],
)
def test_remote_failure_reports_only_fixed_codes(
    plugin, monkeypatch, hybrid_transport, exit_code, stage, code
):
    def run(argv, **kwargs):
        assert kwargs["stderr"] == plugin.subprocess.DEVNULL
        return NS(returncode=exit_code, stdout=b"private-activation-test-value")

    monkeypatch.setattr(plugin.subprocess, "run", run)
    with pytest.raises(plugin.HybridFailure) as caught:
        plugin.hybrid_action(action(), int(time.time()) + 300)
    assert str(caught.value) == (
        f"Hybrid request incomplete: stage={stage} code={code} exit_code={exit_code}"
    )


@pytest.mark.parametrize(
    "case", ["timeout", "ssh-start", "invalid-response", "oversized-response"]
)
def test_transport_and_response_failures_never_include_private_output(
    plugin, monkeypatch, hybrid_transport, case
):
    def run(argv, **kwargs):
        if case == "timeout":
            raise plugin.subprocess.TimeoutExpired(
                ["private-command"],
                1,
                output=b"private-output",
                stderr=b"private-error",
            )
        if case == "ssh-start":
            raise OSError("private-key-path")
        return NS(
            returncode=0,
            stdout=b"private-output" * (2000 if case == "oversized-response" else 1),
        )

    monkeypatch.setattr(plugin.subprocess, "run", run)
    with pytest.raises(plugin.HybridFailure) as caught:
        plugin.hybrid_action(action(), int(time.time()) + 300)
    expected = {
        "timeout": "stage=execution code=deadline_exceeded",
        "ssh-start": "stage=ssh code=start_failed",
        "invalid-response": "stage=response code=invalid exit_code=0",
        "oversized-response": "stage=response code=invalid exit_code=0",
    }
    assert str(caught.value) == "Hybrid request incomplete: " + expected[case]
    assert caught.value.__suppress_context__


@pytest.mark.parametrize(
    "gate,code,exit_code",
    [
        ("raise TimeoutError('private-setup-input')", b"print('must-not-run')", 80),
        ("raise ValueError('private-marker-input')", b"print('must-not-run')", 81),
        (
            "raise RuntimeError('Original setup prerequisites failed')",
            b"print('must-not-run')",
            83,
        ),
        (None, b"raise RuntimeError('private-activation-test-value')", 82),
        (None, b"import sys;sys.exit('private-error')", 82),
        (None, b"import sys;sys.exit(255)", 82),
        (None, b"print('public-success')", 0),
        ("setup_passed=True", b"assert setup_passed;print('public-success')", 0),
        (None, b"import sys;print('public-success');sys.exit(0)", 0),
    ],
)
def test_actual_remote_wrapper_distinguishes_stages_without_tracebacks(
    plugin, gate, code, exit_code
):
    result = plugin.subprocess.run(
        [sys.executable, "-I", "-c", plugin.hybrid_bootstrap(code, gate)],
        capture_output=True,
        timeout=10,
    )
    assert result.returncode == exit_code
    assert result.stderr == b""
    assert result.stdout == (b"public-success\n" if exit_code == 0 else b"")


def test_wrong_provider_instance_fails_before_ssh(plugin, monkeypatch):
    value = action()
    monkeypatch.setattr(plugin, "handle_for", lambda name: object())
    monkeypatch.setattr(plugin, "inventory", lambda *a, **kw: {"instances": []})
    with pytest.raises(plugin.Refusal):
        plugin.hybrid_action(value, int(time.time()) + 300)


@pytest.mark.parametrize(
    "case",
    [
        "delayed",
        "wrong-scope",
        "wrong-owner",
        "symlink",
        "timeout",
        "failed",
        "failed-and-complete",
        "failed-wrong-scope",
        "failed-symlink",
        "failed-wrong-owner",
        "failed-wrong-mode",
        "failed-wrong-reason",
        "failed-null",
    ],
)
def test_setup_gate_requires_completed_original_setup(
    plugin, monkeypatch, tmp_path, case
):
    """Execute the real remote gate against files; only emulate root ownership."""
    import builtins
    import os

    marker = tmp_path / "nebius-setup-complete.json"
    tmp_path.chmod(0o700)
    monkeypatch.setattr(plugin, "SETUP_MARKER", str(marker))
    value = selection()
    expected = {
        "version": 1,
        "status": "complete",
        **{
            k: value[k]
            for k in ("org_id", "workspace_id", "operation_id", "allocation_id")
        },
    }
    ticks = [0]

    def write():
        marker.write_text(json.dumps(expected))
        marker.chmod(0o600)

    if case.startswith("failed"):
        failure = marker.with_name("nebius-setup-failed.json")
        document = {
            **expected,
            "status": "failed",
            "stage": "setup",
            "reason": "prerequisite_failed",
        }
        if case == "failed-wrong-scope":
            document["allocation_id"] = "stale-allocation"
        if case == "failed-wrong-reason":
            document["reason"] = "untrusted-provider-text"
        failure.write_text(json.dumps(None if case == "failed-null" else document))
        failure.chmod(0o644 if case == "failed-wrong-mode" else 0o600)
        if case == "failed-symlink":
            target = failure.with_suffix(".target")
            failure.rename(target)
            failure.symlink_to(target)
        if case == "failed-and-complete":
            write()
    elif case == "wrong-scope":
        expected["operation_id"] = "55555555-5555-4555-8555-555555555555"
        write()
    elif case in {"wrong-owner", "symlink"}:
        write()
        if case == "symlink":
            target = marker.with_suffix(".target")
            marker.rename(target)
            marker.symlink_to(target)

    def sleep(_):
        ticks[0] += 1
        if case == "delayed":
            write()

    def ownership(observed):
        return NS(
            st_mode=observed.st_mode,
            st_uid=1000 if case in {"wrong-owner", "failed-wrong-owner"} else 0,
            st_size=observed.st_size,
        )

    fake_os = NS(
        **{
            name: getattr(os, name)
            for name in ("open", "close", "read", "O_RDONLY", "O_NOFOLLOW", "path")
        }
    )
    fake_os.fstat = lambda fd: ownership(os.fstat(fd))
    fake_os.lstat = lambda path: ownership(os.lstat(path))
    original_import = builtins.__import__

    def imports(name, *args, **kwargs):
        if name == "os":
            return fake_os
        if name == "time":
            return NS(time=lambda: ticks[0], sleep=sleep)
        return original_import(name, *args, **kwargs)

    namespace = {"__builtins__": {**vars(builtins), "__import__": imports}}
    program = plugin.setup_gate(value, 10) + "\nworkload_started=True"
    if case == "delayed":
        exec(compile(program, "<actual-setup-gate>", "exec"), namespace)
        assert ticks[0] == 1 and namespace["workload_started"] is True
    else:
        with pytest.raises((AssertionError, RuntimeError, OSError)):
            exec(compile(program, "<actual-setup-gate>", "exec"), namespace)
        assert "workload_started" not in namespace
        if case.startswith("failed"):
            assert ticks[0] == 0  # Failure/refusal is immediate, never a deadline wait.


@pytest.mark.parametrize(
    "token,tenant",
    [("alternate-token", "tenant-" + "d" * 20), (None, "tenant-" + "e" * 20)],
)
def test_sdk_refuses_alternate_token_or_tenant(plugin, monkeypatch, token, tenant):
    selected = {
        "credential_id": "44444444-4444-4444-8444-444444444444",
        "tenant_id": "tenant-" + "d" * 20,
        "project_id": PROJECT,
    }
    monkeypatch.setattr(plugin, "selected_connection", lambda: selected)
    called = []
    adaptor = NS(
        get_iam_token=lambda: token,
        get_tenant_id=lambda: tenant,
        credentials_path=lambda: "~/.nebius/credentials.json",
        sdk=lambda: called.append(True),
    )
    adaptors = ModuleType("sky.adaptors")
    adaptors.nebius = adaptor
    monkeypatch.setitem(sys.modules, "sky.adaptors", adaptors)
    sys.modules["sky"].skypilot_config = NS(
        get_effective_region_config=lambda **kw: selected
    )
    with pytest.raises(plugin.Refusal):
        plugin.Provider()
    assert not called


def queued_input(plugin, monkeypatch, tmp_path):
    value = action()
    value.update(
        request_id="77777777-7777-4777-8777-777777777777",
        deadline=1300,
        binding={
            "provider": "nebius",
            "credential_id": "44444444-4444-4444-8444-444444444444",
            "tenant_id": "tenant-" + "d" * 20,
            "project_id": PROJECT,
            "region": "eu-north1",
        },
    )
    selected = {
        k: value["binding"][k] for k in ("credential_id", "tenant_id", "project_id")
    }
    monkeypatch.setattr(plugin, "selected_connection", lambda: selected)
    monkeypatch.setattr(plugin.time, "time", lambda: 1000)
    key = tmp_path / "backend-key"
    key.write_text("private-backend-key-test-only")
    monkeypatch.setattr(plugin, "PRIVATE_KEY", key)
    return value


@pytest.mark.asyncio
async def test_async_queue_never_stores_plaintext_or_reenqueues(
    plugin, monkeypatch, tmp_path
):
    value = queued_input(plugin, monkeypatch, tmp_path)
    stored = {}
    scheduled = []

    async def get(identifier):
        return stored.get(identifier)

    async def schedule(identifier, **kwargs):
        scheduled.append(kwargs)
        stored[identifier] = NS(
            name="sky.adp.nebius.hybrid",
            request_body=kwargs["request_body"],
            cluster_name=value["cluster_name"],
            should_retry=False,
        )

    requests = NS(get_request_async=get, ScheduleType=NS(LONG="long"))
    monkeypatch.setitem(sys.modules, "sky.server.requests.requests", requests)
    monkeypatch.setitem(
        sys.modules, "sky.server.requests.executor", NS(schedule_request_async=schedule)
    )
    request = NS(state=NS(auth_user=None))
    public = await plugin.submit_hybrid_request(value, request)
    assert public["action"] == "join"
    assert len(scheduled) == 1 and scheduled[0]["retryable"] is False
    body = scheduled[0]["request_body"]
    assert b"private-activation-test-value" not in pickle.dumps(body)
    assert "private-activation-test-value" not in body.model_dump_json()
    assert "private-backend-key-test-only" not in body.model_dump_json()
    assert scheduled[0]["func"] is plugin.execute_hybrid_request
    assert await plugin.submit_hybrid_request(value, request) == public
    assert len(scheduled) == 1


@pytest.mark.parametrize(
    "tamper", ["request", "node", "deadline", "script-action", "expired"]
)
def test_sealed_action_binds_identity_and_deadline(
    plugin, monkeypatch, tmp_path, tamper
):
    value = queued_input(plugin, monkeypatch, tmp_path)
    public = {k: v for k, v in value.items() if k != "input"}
    public["action"] = "join"
    encrypted = plugin.seal_input(value["input"], public)
    monkeypatch.setattr(
        plugin, "Provider", lambda: NS(identity=lambda: value["binding"])
    )
    calls = []
    monkeypatch.setattr(plugin, "hybrid_action", lambda *args: calls.append(args))
    if tamper == "request":
        public["request_id"] = "88888888-8888-4888-8888-888888888888"
    if tamper == "node":
        public["instance_id"] = "computeinstance-" + "e" * 20
    if tamper == "deadline":
        public["deadline"] = 1299
    if tamper == "script-action":
        public["action"] = "finalize"
    if tamper == "expired":
        monkeypatch.setattr(plugin.time, "time", lambda: 1400)
    with pytest.raises(plugin.Refusal, match="Hybrid request incomplete"):
        plugin.execute_hybrid_request(public, encrypted)
    assert calls == []


def test_sealed_action_decrypts_only_inside_fixed_worker(plugin, monkeypatch, tmp_path):
    value = queued_input(plugin, monkeypatch, tmp_path)
    public = {k: v for k, v in value.items() if k != "input"}
    public["action"] = "join"
    encrypted = plugin.seal_input(value["input"], public)
    monkeypatch.setattr(
        plugin, "Provider", lambda: NS(identity=lambda: value["binding"])
    )
    calls = []

    def fixed(step, deadline):
        calls.append((step, deadline))
        return {"public": "only"}

    monkeypatch.setattr(plugin, "hybrid_action", fixed)
    assert plugin.execute_hybrid_request(public, encrypted) == {"public": "only"}
    assert calls[0][0]["input"]["activation_code"] == "private-activation-test-value"
    assert calls[0][1] == 1300


@pytest.mark.parametrize("known", [True, False])
def test_native_request_error_retains_only_validated_diagnostics(
    plugin, monkeypatch, tmp_path, known
):
    import traceback

    value = queued_input(plugin, monkeypatch, tmp_path)
    public = {k: v for k, v in value.items() if k != "input"}
    public["action"] = "join"
    encrypted = plugin.seal_input(value["input"], public)
    monkeypatch.setattr(
        plugin, "Provider", lambda: NS(identity=lambda: value["binding"])
    )

    def fail(*args):
        if known:
            error = plugin.HybridFailure("setup", "marker_rejected", 81)
            error.args = ("private-activation-test-value",)
            raise error
        raise RuntimeError("private-activation-test-value")

    monkeypatch.setattr(plugin, "hybrid_action", fail)
    with pytest.raises(plugin.Refusal) as caught:
        plugin.execute_hybrid_request(public, encrypted)
    rendered = "".join(traceback.format_exception(caught.value))
    assert "private-activation-test-value" not in rendered
    assert str(caught.value) == (
        "Hybrid request incomplete: stage=setup code=marker_rejected exit_code=81"
        if known
        else "Hybrid request incomplete; reconcile the original instance and request"
    )


@pytest.mark.parametrize(
    "stage,code,exit_code",
    [
        ("private-input", "marker_rejected", 81),
        ("setup", "private-input", 81),
        ("setup", "marker_rejected", "private-input"),
        ("setup", "marker_rejected", 999999),
    ],
)
def test_diagnostic_vocabulary_is_bounded(plugin, stage, code, exit_code):
    with pytest.raises(plugin.Refusal) as caught:
        plugin.HybridFailure(stage, code, exit_code)
    assert "private-input" not in str(caught.value)


@pytest.mark.asyncio
async def test_status_returns_no_body_or_private_error(plugin, monkeypatch, tmp_path):
    value = queued_input(plugin, monkeypatch, tmp_path)
    public = {k: v for k, v in value.items() if k != "input"}
    public["action"] = "join"
    original = NS(
        name="sky.adp.nebius.hybrid",
        request_body=plugin.HybridRequestBody(
            public=public, sealed_input="private-ciphertext"
        ),
        cluster_name=value["cluster_name"],
        should_retry=False,
        status=NS(value="FAILED"),
        error="private-activation-test-value",
        return_value=None,
    )

    async def get(identifier):
        return original

    monkeypatch.setitem(
        sys.modules, "sky.server.requests.requests", NS(get_request_async=get)
    )
    result = await plugin.hybrid_request_status(public)
    assert result == {"handle": public, "status": "FAILED", "result": None}
    assert "private" not in json.dumps(result)


def test_inventory_covers_gpu_cluster_and_security_group(plugin):
    value = selection()
    instance, disk = resources(value["cluster_name"])
    gpu = "computegpucluster-" + "d" * 20
    security = "vpcsecuritygroup-" + "e" * 20
    instance.spec = NS(
        gpu_cluster=NS(id=gpu),
        network_interfaces=[NS(security_groups=[NS(id=security)])],
    )
    provider = FakeProvider([instance], [disk])
    provider.items["GpuCluster"] = [
        NS(
            metadata=NS(id=gpu, name=value["cluster_name"], parent_id=PROJECT),
            status=NS(instances=[INSTANCE], reconciling=False),
        )
    ]
    provider.items["SecurityGroup"] = [
        NS(
            metadata=NS(
                id=security, name="sky-sg-" + value["cluster_name"], parent_id=PROJECT
            ),
            status=NS(state=NS(name="READY")),
        )
    ]
    result = plugin.inventory(value, provider, handle(value["cluster_name"]))
    assert result["gpu_clusters"][0]["instance_ids"] == [INSTANCE]
    assert result["security_groups"][0]["id"] == security
    provider.items["SecurityGroup"] = []
    with pytest.raises(plugin.Refusal):
        plugin.inventory(value, provider, handle(value["cluster_name"]))


@pytest.mark.parametrize(
    "invalid", [None, "public", "duplicate", "command", "dns-type", "noncanonical"]
)
def test_wireguard_public_peer_route_contract_matches_executor(plugin, invalid):
    value = action()
    value["script"] = "hybrid_wireguard"
    value["script_sha256"] = json.loads(
        (SOURCE.parent / "hybrid/manifest.json").read_text()
    )["hybrid_wireguard"]
    value["input"] = {
        "operation_id": value["operation_id"],
        "role": "node",
        "action": "add",
        "gateway_vpc_ip": "10.0.80.10",
        "gateway_vpc_cidr": "10.0.0.0/16",
        "node_tunnel_ip": "10.210.0.2",
        "gateway_public_key": "example",
        "gateway_tunnel_ip": "10.210.0.1",
        "gateway_endpoint": "198.51.100.10",
        "port": 51820,
        "allowed_cidrs": ["10.0.0.0/16", "10.210.0.1/32"],
        "private_api_dns": True,
        "provider_private_ips": ["10.0.0.14", "10.0.0.47"],
    }
    if invalid == "public":
        value["input"]["provider_private_ips"] = ["8.8.8.8"]
    elif invalid == "duplicate":
        value["input"]["provider_private_ips"] = ["10.0.0.14", "10.0.0.14"]
    elif invalid == "command":
        value["input"]["provider_private_ips"] = ["10.0.0.14; id"]
    elif invalid == "dns-type":
        value["input"]["private_api_dns"] = "true"
    elif invalid == "noncanonical":
        value["input"]["provider_private_ips"] = ["10.0.0.47", "10.0.0.14"]
    from superplane_executor.nebius_backend import private_input
    from harness_jobs.identity import OperationRefused

    if invalid:
        with pytest.raises(plugin.Refusal):
            plugin.script_input(value)
        with pytest.raises(OperationRefused):
            private_input(value, "hybrid_wireguard", value["input"])
    else:
        code, payload = plugin.script_input(value)
        assert code == (SOURCE.parent / "hybrid/hybrid_wireguard.py").read_bytes()
        assert private_input(value, "hybrid_wireguard", payload) == value["input"]
