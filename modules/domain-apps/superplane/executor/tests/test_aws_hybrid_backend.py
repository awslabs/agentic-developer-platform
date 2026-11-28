"""Real adapter/protocol tests with EC2 responses; no cloud writes."""

import base64
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace as NS

import pytest
from harness_jobs.identity import OperationRefused

from superplane_executor.aws_hybrid_backend import AWSHybridBackend
from superplane_executor.nebius_backend import SCRIPT_DIGESTS

MODULE = Path(__file__).resolve().parents[2]
ACCOUNT = "000000000002"
INSTANCE = "i-0123456789abcdef0"
DISK = "vol-0123456789abcdef0"
ENI = "eni-0123456789abcdef0"
SIR = "sir-12345678"


def selected():
    return {
        "provider": "aws",
        "account_id": ACCOUNT,
        "region": "us-east-2",
        "binding": {
            "region": "us-east-2",
            "image_id": "ami-0123456789abcdef0",
            "vpc_name": "fixture",
            "security_group": "fixture",
            "instance_profile": "fixture-node",
            "vpc_id": "vpc-0123456789abcdef0",
            "security_group_id": "sg-0123456789abcdef0",
            "subnet_ids": ["subnet-0123456789abcdef0"],
        },
        "accelerators": ["A10G:1"],
        "max_gpus_per_node": 1,
        "node_count": 1,
        "disk_size": 100,
    }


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


@pytest.fixture
def plugins(monkeypatch):
    plugins = ModuleType("sky.server.plugins")
    plugins.BasePlugin = type("BasePlugin", (), {})
    plugins.PluginContext = NS(UVICORN="uvicorn")
    from pydantic import BaseModel

    payloads = ModuleType("sky.server.requests.payloads")
    payloads.RequestBody = BaseModel
    for name, value in {
        "sky": ModuleType("sky"),
        "sky.server": ModuleType("sky.server"),
        "sky.server.plugins": plugins,
        "sky.server.requests": ModuleType("sky.server.requests"),
        "sky.server.requests.payloads": payloads,
        "sky.server.constants": NS(REQUEST_NAME_PREFIX="sky."),
        "sky.catalog": NS(
            get_accelerators_from_instance_type=lambda *a, **kw: {"A10G": 1}
        ),
    }.items():
        monkeypatch.setitem(sys.modules, name, value)
    output = []
    for name in ("nebius_backend", "aws_hybrid_backend"):
        spec = importlib.util.spec_from_file_location(
            name, MODULE / "images/skypilot" / (name + ".py")
        )
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        output.append(module)
    return output


class Provider:
    def __init__(self, plugin):
        self.plugin = plugin
        self.binding = selected()
        self.scope = selection()
        tags = [
            {"Key": k, "Value": v}
            for k, v in plugin.allocation_tags(self.scope).items()
        ]
        region = self.binding["binding"]
        self.instance = {
            "InstanceId": INSTANCE,
            "Tags": tags,
            "State": {"Name": "running"},
            "ImageId": region["image_id"],
            "VpcId": region["vpc_id"],
            "SubnetId": region["subnet_ids"][0],
            "InstanceLifecycle": "spot",
            "InstanceType": "g5.xlarge",
            "PrivateIpAddress": "10.2.0.2",
            "PublicIpAddress": "192.0.2.2",
            "IamInstanceProfile": {
                "Arn": f"arn:aws:iam::{ACCOUNT}:instance-profile/fixture-node"
            },
            "SecurityGroups": [{"GroupId": region["security_group_id"]}],
            "BlockDeviceMappings": [
                {"Ebs": {"VolumeId": DISK, "DeleteOnTermination": True}}
            ],
            "NetworkInterfaces": [{"NetworkInterfaceId": ENI}],
        }
        self.rows = {
            "describe_instances": [{"OwnerId": ACCOUNT, "Instances": [self.instance]}],
            "describe_volumes": [
                {
                    "VolumeId": DISK,
                    "Tags": tags,
                    "State": "in-use",
                    "Size": 100,
                    "Encrypted": True,
                    "Attachments": [{"InstanceId": INSTANCE}],
                }
            ],
            "describe_network_interfaces": [
                {
                    "NetworkInterfaceId": ENI,
                    "TagSet": tags,
                    "Status": "in-use",
                    "OwnerId": ACCOUNT,
                    "VpcId": region["vpc_id"],
                    "SubnetId": region["subnet_ids"][0],
                }
            ],
            "describe_spot_instance_requests": [
                {"SpotInstanceRequestId": SIR, "Tags": tags, "State": "active"}
            ],
        }

    def identity(self):
        return {**self.binding, "configured": True}

    def pages(self, method, key, **kwargs):
        return copy.deepcopy(self.rows[method])


def read_inventory(aws, provider):
    value = {
        **selection(),
        "binding": selected(),
        "cloud_cluster_name": selection()["cluster_name"] + "-12345678",
    }
    return aws.inventory(value, provider=provider)


@pytest.mark.parametrize("instance_state", ["running", "shutting-down"])
async def test_real_client_retains_spot_and_eni_absence(
    plugins, monkeypatch, instance_state
):
    _, aws = plugins
    provider = Provider(aws)
    provider.instance["State"]["Name"] = instance_state
    monkeypatch.setattr(aws, "handle_for", lambda name: None)

    async def authorize():
        pass

    class Sky:
        async def request(self, method, path, **kwargs):
            assert path == "/internal/aws-hybrid/inventory"
            return NS(json=lambda: aws.inventory(kwargs["json"], provider=provider))

    backend = AWSHybridBackend(Sky(), selected(), authorize)
    scope = selection()
    retained = backend.inventory_seed(scope, scope["cluster_name"] + "-12345678")
    result = await backend.inventory(scope, previous=retained)
    assert result["observation"]["instances"][0]["state"] == instance_state.upper()
    assert result["observation"]["absent_instance_ids"] == []
    assert result["retention"]["spot_request_ids"] == [SIR]
    assert result["retention"]["network_interface_ids"] == [ENI]
    assert result["observation"]["security_groups"] == []  # existing shared SG
    provider.rows = {k: [] for k in provider.rows}
    gone = await backend.inventory(scope, previous=result["retention"])
    assert gone["observation"]["absent_instance_ids"] == [INSTANCE]
    assert gone["observation"]["absent_spot_request_ids"] == [SIR]
    assert gone["observation"]["absent_network_interface_ids"] == [ENI]


@pytest.mark.parametrize(
    "choices,model,count,allowed",
    [
        (["H100:1"], "H100", 1, True),
        (["H100:1"], "H100", 8, True),
        (["H100:1", "A100:8"], "H100", 4, True),
        (["H100:1", "A100:8"], "A100", 4, False),
        (["H100:1"], "A100", 1, False),
        (["H100:1"], "H100", 9, False),
        (["H100:1"], "H100", 0, False),
        (["H100:1"], "H100", 1.5, False),
        (["H100:1"], "H100", True, False),
    ],
)
async def test_actual_instance_gpu_shape_meets_requested_minimum_and_ceiling(
    plugins, monkeypatch, choices, model, count, allowed
):
    _, aws = plugins
    provider = Provider(aws)
    binding = selected()
    binding.update(accelerators=choices, max_gpus_per_node=8)
    provider.binding = binding
    monkeypatch.setattr(aws, "handle_for", lambda name: None)
    monkeypatch.setattr(
        sys.modules["sky.catalog"],
        "get_accelerators_from_instance_type",
        lambda *a, **kw: {model: count},
    )

    async def authorize():
        pass

    class Sky:
        async def request(self, method, path, **kwargs):
            return NS(json=lambda: aws.inventory(kwargs["json"], provider=provider))

    backend = AWSHybridBackend(Sky(), binding, authorize)
    scope = selection()
    previous = backend.inventory_seed(scope, scope["cluster_name"] + "-12345678")
    if allowed:
        result = await backend.inventory(scope, previous=previous)
        row = result["observation"]["instances"][0]
        assert (row["gpu_model"], row["gpu_count"]) == (model, count)
    else:
        with pytest.raises(OperationRefused):
            await backend.inventory(scope, previous=previous)


@pytest.mark.parametrize(
    "shape,allowed",
    [
        ({"gpu_model": "A10G", "gpu_count": 1}, True),
        ({}, True),  # Historical rows remain readable for cleanup.
        ({"gpu_model": "A10G"}, False),
        ({"gpu_count": 1}, False),
        ({"gpu_model": "H100", "gpu_count": 1}, False),
        ({"gpu_model": "A10G", "gpu_count": 8}, False),
        ({"gpu_model": "A10G", "gpu_count": True}, False),
    ],
)
async def test_executor_revalidates_provider_gpu_shape(
    plugins, monkeypatch, shape, allowed
):
    _, aws = plugins
    provider = Provider(aws)
    monkeypatch.setattr(aws, "handle_for", lambda name: None)

    async def authorize():
        pass

    class Sky:
        async def request(self, method, path, **kwargs):
            value = aws.inventory(kwargs["json"], provider=provider)
            for row in value["instances"]:
                row.pop("gpu_model")
                row.pop("gpu_count")
                row.update(shape)
            return NS(json=lambda: value)

    backend = AWSHybridBackend(Sky(), selected(), authorize)
    scope = selection()
    previous = backend.inventory_seed(scope, scope["cluster_name"] + "-12345678")
    if allowed:
        await backend.inventory(scope, previous=previous)
    else:
        with pytest.raises(OperationRefused):
            await backend.inventory(scope, previous=previous)


def test_eni_inventory_uses_actual_ec2_response_tag_field(plugins, monkeypatch):
    from botocore.session import get_session

    _, aws = plugins
    provider = Provider(aws)
    monkeypatch.setattr(aws, "handle_for", lambda name: None)
    shape = (
        get_session()
        .get_service_model("ec2")
        .operation_model("DescribeNetworkInterfaces")
        .output_shape.members["NetworkInterfaces"]
        .member
    )
    assert "TagSet" in shape.members and "Tags" not in shape.members
    assert "Tags" not in provider.rows["describe_network_interfaces"][0]
    result = read_inventory(aws, provider)
    assert result["complete"] is True
    assert [row["id"] for row in result["network_interfaces"]] == [ENI]


@pytest.mark.parametrize("case", ["missing", "wrong_field", "foreign", "duplicate"])
def test_eni_real_tagset_keeps_exact_ownership_checks(plugins, monkeypatch, case):
    _, aws = plugins
    provider = Provider(aws)
    monkeypatch.setattr(aws, "handle_for", lambda name: None)
    row = provider.rows["describe_network_interfaces"][0]
    if case == "missing":
        row.pop("TagSet")
    elif case == "wrong_field":
        row["Tags"] = row.pop("TagSet")
    elif case == "foreign":
        row["TagSet"] = [
            {**tag, "Value": "foreign-operation"}
            if tag["Key"] == "superplane-operation"
            else tag
            for tag in row["TagSet"]
        ]
    else:
        row["TagSet"] = [*row["TagSet"], row["TagSet"][0]]
    with pytest.raises(aws.Refusal):
        read_inventory(aws, provider)


def test_retained_retagged_eni_is_refused_instead_of_reported_absent(
    plugins, monkeypatch
):
    _, aws = plugins
    provider = Provider(aws)
    monkeypatch.setattr(aws, "handle_for", lambda name: None)
    row = provider.rows["describe_network_interfaces"][0]
    row["TagSet"] = [{"Key": "superplane-capacity", "Value": "another-allocation"}]
    calls = []

    def pages(method, key, **kwargs):
        calls.append((method, kwargs["Filters"][0]["Name"]))
        if (
            method == "describe_network_interfaces"
            and kwargs["Filters"][0]["Name"] == "network-interface-id"
        ):
            return [row]
        return []

    provider.pages = pages
    with pytest.raises(aws.Refusal):
        aws.inventory(
            {
                **selection(),
                "binding": selected(),
                "cloud_cluster_name": selection()["cluster_name"],
                "network_interface_ids": [ENI],
            },
            provider=provider,
        )
    assert ("describe_network_interfaces", "network-interface-id") in calls


@pytest.mark.parametrize(
    "case",
    [
        "account",
        "operation",
        "image",
        "subnet",
        "profile",
        "ondemand",
        "gpu",
        "disk",
        "eni",
        "pagination",
    ],
)
def test_wrong_provider_shape_or_ownership_refused(plugins, monkeypatch, case):
    _, aws = plugins
    provider = Provider(aws)
    monkeypatch.setattr(aws, "handle_for", lambda name: None)
    if case == "account":
        provider.binding["account_id"] = "000000000003"
    elif case == "operation":
        provider.instance["Tags"] = [
            {"Key": "superplane-capacity", "Value": selection()["cluster_name"]}
        ]
    elif case == "image":
        provider.instance["ImageId"] = "ami-fffffffffffffffff"
    elif case == "subnet":
        provider.instance["SubnetId"] = "subnet-fffffffffffffffff"
    elif case == "profile":
        provider.instance["IamInstanceProfile"]["Arn"] += "-other"
    elif case == "ondemand":
        provider.instance.pop("InstanceLifecycle")
    elif case == "gpu":
        sys.modules["sky.catalog"].get_accelerators_from_instance_type = (
            lambda *a, **kw: {"H100": 8}
        )
    elif case == "disk":
        provider.rows["describe_volumes"][0]["Encrypted"] = False
    elif case == "eni":
        provider.rows["describe_network_interfaces"][0]["OwnerId"] = "000000000003"
    elif case == "pagination":
        provider.pages = lambda *a, **kw: (_ for _ in ()).throw(
            aws.Refusal("incomplete")
        )
    with pytest.raises(aws.Refusal):
        read_inventory(aws, provider)


def test_retained_retagged_instance_is_not_absence(plugins, monkeypatch):
    _, aws = plugins
    provider = Provider(aws)
    monkeypatch.setattr(aws, "handle_for", lambda name: None)
    original = provider.pages

    def pages(method, key, **kwargs):
        if kwargs["Filters"][0]["Name"] == "tag:superplane-capacity":
            return []
        return original(method, key, **kwargs)

    provider.pages = pages
    value = {
        **selection(),
        "binding": selected(),
        "cloud_cluster_name": selection()["cluster_name"],
        "instance_ids": [INSTANCE],
    }
    with pytest.raises(aws.Refusal):
        aws.inventory(value, provider=provider)


def test_aws_hybrid_uses_exact_runner_and_private_stdin(plugins, monkeypatch):
    common, aws = plugins
    node = NS(instance_id=INSTANCE)

    class Runner:
        ip = "192.0.2.2"
        enable_interactive_auth = False
        _ssh_proxy_command = _ssh_proxy_jump = _docker_ssh_proxy_command = None

        def ssh_base_command(self, **kwargs):
            return ["ssh", "fixture"]

    runner = Runner()
    handle = NS(
        cached_cluster_info=NS(
            provider_name="aws",
            get_head_instance=lambda: node,
            get_worker_instances=lambda: [],
        ),
        get_command_runners=lambda **kw: [runner],
    )
    monkeypatch.setattr(aws, "handle_for", lambda name: handle)
    monkeypatch.setattr(
        aws,
        "inventory",
        lambda *a, **kw: {
            "instances": [
                {"id": INSTANCE, "state": "RUNNING", "addresses": ["192.0.2.2"]}
            ]
        },
    )
    monkeypatch.setitem(sys.modules, "sky.utils", ModuleType("sky.utils"))
    monkeypatch.setitem(
        sys.modules,
        "sky.utils.command_runner",
        NS(SSHCommandRunner=Runner, SshMode=NS(NON_INTERACTIVE="noninteractive")),
    )
    private = {
        "operation_id": selection()["operation_id"],
        "action": "join",
        "gateway_node_ip": "10.0.0.8",
        "gateway_vpc_cidr": "10.0.0.0/24",
        "network_mode": "wireguard-dnat",
        "eks_remote_node_cidrs": ["10.1.0.0/16"],
        "region": "us-west-2",
        "cluster_name": "fixture",
        "activation_id": "77777777-7777-4777-8777-777777777777",
        "activation_code": "private-activation-test-value",
        "nodeadm_sha256": "a" * 64,
        "expected_gpus": 1,
        "nodeadm_validation_skips": ["cni-validation", "node-ip-validation"],
    }
    value = {
        **selection(),
        "instance_id": INSTANCE,
        "script": "hybrid_node",
        "script_sha256": SCRIPT_DIGESTS["hybrid_node"],
        "input": private,
    }
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return NS(
            returncode=0,
            stdout=b'{"status":"joined","managed_node_id":"mi-00000000000000000","workload_verified":false}',
        )

    monkeypatch.setattr(common.subprocess, "run", run)
    result = common.hybrid_action(value, int(time.time()) + 300, aws_binding=selected())
    assert result["instance_id"] == INSTANCE
    assert private["activation_code"] not in json.dumps(calls[0][0])
    assert (
        json.loads(calls[0][1]["input"])["activation_code"]
        == private["activation_code"]
    )
    node.instance_id = "i-fffffffffffffffff"
    with pytest.raises(common.Refusal):
        common.hybrid_action(value, int(time.time()) + 300, aws_binding=selected())
    assert len(calls) == 1


def test_existing_ssh_key_seals_requests_without_plaintext(
    plugins, monkeypatch, tmp_path
):
    common, aws = plugins
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    scope = selection()
    user_hash = hashlib.sha256(scope["cluster_name"].encode()).hexdigest()[:8]
    key = tmp_path / ".sky/clients" / user_hash / "ssh/sky-key"
    key.parent.mkdir(parents=True)
    key.write_bytes(b"existing-private-ssh-key-test")
    key.chmod(0o600)
    public = {**scope, "binding": selected()}
    encoded = common.seal_input({"activation_code": "private-value"}, public)
    assert "private-value" not in encoded
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = base64.b64decode(encoded)
    assert json.loads(
        AESGCM(aws.wrapping_key(public)).decrypt(
            raw[:12], raw[12:], common.associated_data(public)
        )
    ) == {"activation_code": "private-value"}
    key.chmod(0o644)
    with pytest.raises(common.Refusal):
        aws.wrapping_key(public)


async def test_aws_native_request_is_encrypted_idempotent_and_bound(
    plugins, monkeypatch, tmp_path
):
    common, aws = plugins
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    scope = selection()
    user_hash = hashlib.sha256(scope["cluster_name"].encode()).hexdigest()[:8]
    key = tmp_path / ".sky/clients" / user_hash / "ssh/sky-key"
    key.parent.mkdir(parents=True)
    key.write_bytes(b"existing-private-ssh-key-test")
    key.chmod(0o600)
    request_id = "44444444-4444-4444-8444-444444444444"
    payload = {
        "operation_id": scope["operation_id"],
        "action": "finalize",
        "gateway_node_ip": "10.0.0.8",
        "gateway_vpc_cidr": "10.0.0.0/24",
        "network_mode": "wireguard-dnat",
        "eks_remote_node_cidrs": ["10.1.0.0/16"],
        "region": "us-west-2",
        "managed_node_id": "mi-00000000000000000",
    }
    value = {
        **scope,
        "instance_id": INSTANCE,
        "script": "hybrid_node",
        "script_sha256": SCRIPT_DIGESTS["hybrid_node"],
        "request_id": request_id,
        "deadline": int(time.time()) + 300,
        "binding": selected(),
        "input": payload,
    }
    stored, calls = {}, []

    async def get_request(identifier):
        return stored.get(identifier)

    async def schedule(identifier, **kwargs):
        calls.append(kwargs)
        stored[identifier] = NS(
            name="sky." + kwargs["request_name"],
            request_body=kwargs["request_body"],
            cluster_name=kwargs["request_cluster_name"],
            should_retry=kwargs["retryable"],
            status=NS(value="PENDING"),
        )

    requests = sys.modules["sky.server.requests"]
    requests.requests = NS(get_request_async=get_request, ScheduleType=NS(LONG="long"))
    requests.executor = NS(schedule_request_async=schedule)
    public = await common.submit_hybrid_request(
        value, NS(state=NS(auth_user="fixture"))
    )
    assert (
        await common.submit_hybrid_request(value, NS(state=NS(auth_user="fixture")))
        == public
    )
    assert len(calls) == 1 and calls[0]["request_name"] == "adp.aws.hybrid"
    assert calls[0]["retryable"] is False
    assert payload["managed_node_id"] not in calls[0]["request_body"].model_dump_json()
    assert await common.hybrid_request_status(public) == {
        "handle": public,
        "status": "PENDING",
        "result": None,
    }
    monkeypatch.setattr(
        aws,
        "Provider",
        lambda binding: NS(identity=lambda: {**binding, "configured": True}),
    )
    received = []
    monkeypatch.setattr(
        common,
        "hybrid_action",
        lambda value, deadline, **kw: (
            received.append((value, deadline, kw)) or {"complete": True}
        ),
    )
    body = calls[0]["request_body"]
    assert common.execute_hybrid_request(body.public, body.sealed_input) == {
        "complete": True
    }
    assert (
        received[0][0]["input"] == payload
        and received[0][2]["aws_binding"] == selected()
    )
    changed = copy.deepcopy(body.public)
    changed["binding"]["account_id"] = "000000000003"
    with pytest.raises(common.Refusal):
        common.execute_hybrid_request(changed, body.sealed_input)
    assert len(received) == 1


@pytest.mark.parametrize("db_key_exists", [True, False])
def test_original_encrypted_request_survives_local_key_loss(
    plugins, monkeypatch, tmp_path, db_key_exists
):
    common, aws = plugins
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    scope = selection()
    user_hash = hashlib.sha256(scope["cluster_name"].encode()).hexdigest()[:8]
    key = tmp_path / ".sky/clients" / user_hash / "ssh/sky-key"
    key.parent.mkdir(parents=True)
    original = b"original-existing-database-private-key"
    key.write_bytes(original)
    key.chmod(0o600)
    public = {**scope, "binding": selected()}
    ciphertext = common.seal_input(
        {"activation_code": "original-private-value"}, public
    )
    key.unlink()  # Pod replacement loses local files while request DB survives.
    restored = []

    def restore_only(path):
        restored.append(path)
        if not db_key_exists:
            return False
        Path(path).write_bytes(original)
        Path(path).chmod(0o600)
        return True

    # The pinned SkyPilot restore-only API reads global_user_state.get_ssh_keys;
    # no get_or_generate_keys API is made available to this adapter.
    monkeypatch.setitem(
        sys.modules,
        "sky.utils",
        NS(auth_utils=NS(create_ssh_key_files_from_db=restore_only)),
    )
    if db_key_exists:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        raw = base64.b64decode(ciphertext)
        plaintext = AESGCM(aws.wrapping_key(public)).decrypt(
            raw[:12], raw[12:], common.associated_data(public)
        )
        assert json.loads(plaintext) == {"activation_code": "original-private-value"}
        assert key.read_bytes() == original
    else:
        with pytest.raises(common.Refusal):
            aws.wrapping_key(public)
        assert not key.exists()
    assert restored == [str(key)]
