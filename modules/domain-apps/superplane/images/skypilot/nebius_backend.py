"""Bounded metadata and reviewed hybrid steps inside the existing SkyPilot server.

The authenticated transport is the only network entrypoint. Provider and SSH
keys remain in this backend. This is not a general command execution endpoint.
"""

import base64
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import shlex
import subprocess
import time
import uuid

from sky.server.plugins import BasePlugin, PluginContext
from sky.server.requests.payloads import RequestBody

ROOT = Path(__file__).resolve().parent
CONNECTION = Path("/skypilot-bootstrap/nebius-connection.json")
PREFIX = "/internal/nebius"
MAX_BODY = 98304
SETUP_MARKER = "/var/lib/adp-superplane/nebius-setup-complete.json"


class Refusal(ValueError):
    pass


HYBRID_FAILURES = {
    80: ("setup", "deadline_exceeded"),
    81: ("setup", "marker_rejected"),
    82: ("script", "execution_failed"),
    83: ("setup", "prerequisite_failed"),
    124: ("execution", "deadline_exceeded"),
    137: ("execution", "killed"),
    255: ("ssh", "transport_failed"),
}


class HybridFailure(Refusal):
    """Only fixed diagnostic vocabulary may reach persisted native errors."""

    def __init__(self, stage, code, exit_code=None):
        require(
            (stage, code)
            in set(HYBRID_FAILURES.values())
            | {
                ("ssh", "start_failed"),
                ("remote", "process_failed"),
                ("response", "invalid"),
            }
        )
        require(
            exit_code is None or type(exit_code) is int and -255 <= exit_code <= 255
        )
        self.stage, self.code, self.exit_code = stage, code, exit_code
        super().__init__(
            f"Hybrid request incomplete: stage={stage} code={code}"
            + (f" exit_code={exit_code}" if exit_code is not None else "")
        )


def require(condition):
    if not condition:
        raise Refusal("Selected hybrid operation does not match the installed binding")


def identifier(value):
    require(isinstance(value, str) and str(uuid.UUID(value)) == value)
    return value


def scope(value):
    require(isinstance(value, dict))
    require(
        isinstance(value["org_id"], str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value["org_id"])
    )
    for field in ("workspace_id", "allocation_id", "operation_id"):
        identifier(value[field])
    expected = (
        "sp-"
        + hashlib.sha256(
            json.dumps(
                [value["org_id"], value["workspace_id"], value["allocation_id"]]
            ).encode()
        ).hexdigest()[:32]
    )
    require(value["cluster_name"] == expected)
    return expected


def selected_connection():
    selected = json.loads(CONNECTION.read_bytes())
    require(set(selected) == {"credential_id", "tenant_id", "project_id"})
    identifier(selected["credential_id"])
    require(re.fullmatch(r"tenant-[a-zA-Z0-9]{8,64}", selected["tenant_id"]))
    require(re.fullmatch(r"project-[a-zA-Z0-9]{8,64}", selected["project_id"]))
    return selected


class Provider:
    def __init__(self):
        from sky.adaptors import nebius
        from sky import skypilot_config

        self.api = nebius
        self.selected = selected_connection()
        require(not Path("/home/sky/.nebius/NEBIUS_IAM_TOKEN.txt").exists())
        require(nebius.get_iam_token() is None)
        require(nebius.get_tenant_id() == self.selected["tenant_id"])
        require(
            nebius.credentials_path()
            in ("~/.nebius/credentials.json", "/home/sky/.nebius/credentials.json")
        )
        config = skypilot_config.get_effective_region_config(
            cloud="nebius", region=None, keys=(), default_value={}
        )
        require(
            all(config.get(k) == self.selected[k] for k in ("tenant_id", "project_id"))
        )
        self.sdk = nebius.sdk()

    def identity(self):
        api = self.api
        project = api.sync_call(
            api.iam()
            .ProjectServiceClient(self.sdk)
            .get(
                api.iam().GetProjectRequest(id=self.selected["project_id"]),
                timeout=api.READ_TIMEOUT,
            )
        )
        require(
            project.metadata.id == self.selected["project_id"]
            and project.metadata.parent_id == self.selected["tenant_id"]
        )
        return {
            "provider": "nebius",
            "configured": True,
            **self.selected,
            "region": project.status.region,
        }

    def list_all(self, kind):
        api = self.api
        namespace = api.vpc() if kind == "SecurityGroup" else api.compute()
        service = getattr(namespace, kind + "ServiceClient")(self.sdk)
        request = getattr(namespace, "List" + kind + "sRequest")
        token, seen, output = "", set(), []
        for _ in range(1000):
            page = api.sync_call(
                service.list(
                    request(
                        parent_id=self.selected["project_id"],
                        page_size=100,
                        page_token=token,
                    ),
                    timeout=api.READ_TIMEOUT,
                )
            )
            for item in page.items:
                require(item.metadata.parent_id == self.selected["project_id"])
                output.append(item)
            token = page.next_page_token
            if not token:
                return output
            require(token not in seen)
            seen.add(token)
        raise Refusal("Provider pagination did not complete")


def handle_for(name):
    from sky import global_user_state

    handle = global_user_state.get_handle_from_cluster_name(name)
    if handle is not None:
        require(str(handle.launched_resources.cloud).lower() == "nebius")
        require(handle.cluster_name == name)
    return handle


def cloud_name_for(name, handle, supplied=None):
    cloud_name = handle.cluster_name_on_cloud if handle is not None else supplied
    # SkyPilot appends its user hash to the stable ADP allocation name.
    require(
        isinstance(cloud_name, str)
        and re.fullmatch(re.escape(name) + r"(?:-[0-9a-f]{8})?", cloud_name)
    )
    if supplied is not None:
        require(supplied == cloud_name)
    return cloud_name


def instance_record(item):
    addresses = []
    for interface in item.status.network_interfaces:
        for field in ("ip_address", "public_ip_address"):
            address = getattr(getattr(interface, field, None), "address", "")
            if address:
                addresses.append(str(ipaddress.ip_interface(address).ip))
    return {
        "id": item.metadata.id,
        "name": item.metadata.name,
        "parent_id": item.metadata.parent_id,
        "state": item.status.state.name,
        "addresses": sorted(set(addresses)),
        "disk_ids": sorted({d.id for d in item.status.disk_attachments}),
        "gpu_cluster_id": item.spec.gpu_cluster.id if item.spec.gpu_cluster else "",
        "security_group_ids": sorted(
            {
                g.id
                for interface in item.spec.network_interfaces
                for g in interface.security_groups
            }
        ),
    }


def inventory(value, provider=None, handle=None):
    require(
        set(value)
        <= {
            "org_id",
            "workspace_id",
            "allocation_id",
            "operation_id",
            "cluster_name",
            "cloud_cluster_name",
            "instance_ids",
            "disk_ids",
            "gpu_cluster_ids",
            "security_group_ids",
        }
    )
    name = scope(value)
    provider = provider or Provider()
    binding = provider.identity()
    handle = handle if handle is not None else handle_for(name)
    if handle is not None:
        require(handle.launched_resources.region == binding["region"])
    cloud_name = cloud_name_for(name, handle, value.get("cloud_cluster_name"))
    pattern = re.compile(re.escape(cloud_name) + r"-[0-9a-f]{4}-(?:head|worker)")
    known_instances, known_disks = (
        value.get("instance_ids", []),
        value.get("disk_ids", []),
    )
    for items, prefix in (
        (known_instances, "computeinstance-"),
        (known_disks, "computedisk-"),
    ):
        require(
            isinstance(items, list)
            and len(items) <= 32
            and len(set(items)) == len(items)
        )
        require(
            all(
                isinstance(i, str) and re.fullmatch(prefix + r"[a-zA-Z0-9]{8,64}", i)
                for i in items
            )
        )
    known_gpu = value.get("gpu_cluster_ids", [])
    known_security = value.get("security_group_ids", [])
    for values in (known_gpu, known_security):
        require(
            isinstance(values, list)
            and len(values) <= 32
            and all(
                isinstance(i, str)
                and re.fullmatch(r"[a-z][a-z0-9]*-[a-zA-Z0-9]{8,64}", i)
                for i in values
            )
            and len(set(values)) == len(values)
        )
    instances = []
    for item in provider.list_all("Instance"):
        owned = bool(pattern.fullmatch(item.metadata.name))
        if item.metadata.id in known_instances:
            require(owned)
        if owned:
            instances.append(instance_record(item))
    attached = {disk for item in instances for disk in item["disk_ids"]}
    disks = []
    for item in provider.list_all("Disk"):
        owned = bool(re.fullmatch("disk-" + pattern.pattern, item.metadata.name))
        if item.metadata.id in set(known_disks) | attached:
            require(owned)
        if owned:
            disks.append(
                {
                    "id": item.metadata.id,
                    "name": item.metadata.name,
                    "parent_id": item.metadata.parent_id,
                    "state": item.status.state.name,
                    "read_write_attachment": item.status.read_write_attachment,
                    "read_only_attachments": list(item.status.read_only_attachments),
                }
            )
    require(attached <= {d["id"] for d in disks})
    gpu_clusters, security_groups = [], []
    for kind, expected_name, known, target in (
        ("GpuCluster", cloud_name, known_gpu, gpu_clusters),
        ("SecurityGroup", "sky-sg-" + cloud_name, known_security, security_groups),
    ):
        for item in provider.list_all(kind):
            owned = item.metadata.name == expected_name
            if item.metadata.id in known:
                require(owned)
            if not owned:
                continue
            record = {
                "id": item.metadata.id,
                "name": item.metadata.name,
                "parent_id": item.metadata.parent_id,
            }
            if kind == "GpuCluster":
                record.update(
                    instance_ids=list(item.status.instances),
                    reconciling=item.status.reconciling,
                )
            else:
                record["state"] = item.status.state.name
            target.append(record)
    require(
        {i["gpu_cluster_id"] for i in instances if i["gpu_cluster_id"]}
        <= {g["id"] for g in gpu_clusters}
    )
    require(
        {g for i in instances for g in i["security_group_ids"]}
        <= {g["id"] for g in security_groups}
    )
    return {
        "provider": "nebius",
        **{
            k: binding[k]
            for k in ("credential_id", "tenant_id", "project_id", "region")
        },
        "operation_id": value["operation_id"],
        "cluster_name": name,
        "cloud_cluster_name": cloud_name,
        "complete": True,
        "ownership_basis": "exact-allocation-cloud-name",
        "instances": sorted(instances, key=lambda x: x["id"]),
        "disks": sorted(disks, key=lambda x: x["id"]),
        "absent_instance_ids": sorted(
            set(known_instances) - {i["id"] for i in instances}
        ),
        "absent_disk_ids": sorted(set(known_disks) - {d["id"] for d in disks}),
        "gpu_clusters": sorted(gpu_clusters, key=lambda x: x["id"]),
        "security_groups": sorted(security_groups, key=lambda x: x["id"]),
        "absent_gpu_cluster_ids": sorted(
            set(known_gpu) - {g["id"] for g in gpu_clusters}
        ),
        "absent_security_group_ids": sorted(
            set(known_security) - {g["id"] for g in security_groups}
        ),
    }


def script_input(value):
    require(
        set(value)
        == {
            "org_id",
            "workspace_id",
            "allocation_id",
            "operation_id",
            "cluster_name",
            "instance_id",
            "script",
            "script_sha256",
            "input",
        }
    )
    scope(value)
    require(value["script"] in {"hybrid_node", "hybrid_wireguard"})
    payload = value["input"]
    require(
        isinstance(payload, dict)
        and payload.get("operation_id") == value["operation_id"]
    )
    if value["script"] == "hybrid_wireguard":
        require(
            payload.get("role") == "node" and payload.get("action") in {"add", "verify"}
        )
        required = {
            "operation_id",
            "role",
            "action",
            "gateway_vpc_ip",
            "gateway_vpc_cidr",
            "node_tunnel_ip",
            "gateway_public_key",
            "gateway_tunnel_ip",
            "gateway_endpoint",
            "port",
            "allowed_cidrs",
        }
        require(set(payload) - {"private_api_dns", "provider_private_ips"} == required)
        if "private_api_dns" in payload:
            require(type(payload["private_api_dns"]) is bool)
        if "provider_private_ips" in payload:
            peers = payload["provider_private_ips"]
            require(isinstance(peers, list) and 0 < len(peers) <= 64)
            try:
                require(
                    all(
                        isinstance(ip, str) and ipaddress.IPv4Address(ip).is_private
                        for ip in peers
                    )
                    and peers == sorted(set(peers))
                )
            except ValueError:
                require(False)
    else:
        require(payload.get("action") in {"join", "finalize"})
        fields = {
            "operation_id",
            "action",
            "gateway_node_ip",
            "gateway_vpc_cidr",
            "network_mode",
            "eks_remote_node_cidrs",
            "region",
        }
        extra = (
            {
                "cluster_name",
                "activation_id",
                "activation_code",
                "nodeadm_sha256",
                "expected_gpus",
            }
            if payload["action"] == "join"
            else {"managed_node_id"}
        )
        require(
            fields | extra
            <= set(payload)
            <= fields | extra | {"nodeadm_validation_skips"}
        )
    path = ROOT / "hybrid" / (value["script"] + ".py")
    manifest = json.loads((ROOT / "hybrid/manifest.json").read_bytes())
    code = path.read_bytes()
    require(
        hashlib.sha256(code).hexdigest()
        == value["script_sha256"]
        == manifest[value["script"]]
    )
    require(len(json.dumps(payload).encode()) <= 65536)
    return code, payload


def setup_gate(value, deadline):
    """Wait inside the existing bounded SSH command for this allocation's setup."""
    expected = {
        "version": 1,
        "status": "complete",
        **{
            k: value[k]
            for k in ("org_id", "workspace_id", "operation_id", "allocation_id")
        },
    }
    failed = {
        **expected,
        "status": "failed",
        "stage": "setup",
        "reason": "prerequisite_failed",
    }
    return (
        "import os,stat,json,time\n"
        + "marker="
        + repr(SETUP_MARKER)
        + "\n"
        + "failure_marker="
        + repr(SETUP_MARKER.replace("complete", "failed"))
        + "\n"
        + "expected="
        + repr(expected)
        + "\n"
        + "failed="
        + repr(failed)
        + "\n"
        + "deadline="
        + repr(deadline)
        + "\n"
        + "missing=object()\n"
        + "def read_marker(path):\n"
        + " try:fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW)\n"
        + " except FileNotFoundError:return missing\n"
        + " try:\n"
        + "  parent=os.lstat(os.path.dirname(path));info=os.fstat(fd)\n"
        + "  assert stat.S_ISDIR(parent.st_mode) and parent.st_uid==0 and stat.S_IMODE(parent.st_mode)==0o700\n"
        + "  assert stat.S_ISREG(info.st_mode) and info.st_uid==0 and stat.S_IMODE(info.st_mode)==0o600 and info.st_size<=4096\n"
        + "  return json.loads(os.read(fd,4097))\n"
        + " finally:os.close(fd)\n"
        + "while True:\n"
        + " if time.time()>=deadline-5:raise TimeoutError('Original setup did not complete before hybrid deadline')\n"
        + " failure=read_marker(failure_marker)\n"
        + " if failure is not missing:\n"
        + "  assert failure==failed\n"
        + "  raise RuntimeError('Original setup prerequisites failed')\n"
        + " complete=read_marker(marker)\n"
        + " if complete is missing:time.sleep(1);continue\n"
        + " assert complete==expected\n"
        + " break\n"
    )


def hybrid_bootstrap(code, gate=None):
    """Public fixed wrappers use reserved exits, never exception text or stderr."""

    def execute(source, name):
        encoded = base64.b64encode(source).decode()
        return f"exec(compile(base64.b64decode({encoded!r}),{name!r},'exec'))"

    bootstrap = "import base64,os\n"
    if gate is not None:
        bootstrap += (
            "try:\n " + execute(gate.encode(), "<original-setup-gate>") + "\n"
            "except TimeoutError:os._exit(80)\n"
            "except RuntimeError:os._exit(83)\n"
            "except BaseException:os._exit(81)\n"
        )
    return bootstrap + (
        "try:\n " + execute(code, "<reviewed-hybrid-step>") + "\n"
        "except SystemExit as exc:\n"
        " if exc.code not in (None,0):os._exit(82)\n"
        "except BaseException:os._exit(82)\n"
    )


def hybrid_action(value, deadline, *, aws_binding=None):
    require(type(deadline) is int and time.time() < deadline)
    code, payload = script_input(value)
    name = value["cluster_name"]
    if aws_binding is not None:
        from aws_hybrid_backend import (
            handle_for as selected_handle,
            inventory as selected_inventory,
        )
    else:
        selected_handle, selected_inventory = handle_for, inventory
    handle = selected_handle(name)
    require(handle is not None)
    observed = selected_inventory(
        {
            k: value[k]
            for k in (
                "org_id",
                "workspace_id",
                "allocation_id",
                "operation_id",
                "cluster_name",
            )
        }
        | ({"binding": aws_binding} if aws_binding is not None else {}),
        handle=handle,
    )
    instances = [i for i in observed["instances"] if i["id"] == value["instance_id"]]
    require(len(instances) == 1 and instances[0]["state"] == "RUNNING")
    runners = handle.get_command_runners(force_cached=True, avoid_ssh_control=True)
    info = handle.cached_cluster_info
    require(
        info is not None
        and info.provider_name == ("aws" if aws_binding is not None else "nebius")
    )
    # Each provider instance has its own SSH endpoint. Preserve SkyPilot's
    # exact head-first ordering, without guessing which IP belongs to a node.
    ordered = (
        [info.get_head_instance()] if info.get_head_instance() else []
    ) + info.get_worker_instances()
    require(len(ordered) == len(runners))
    matches = [
        (node, runner)
        for node, runner in zip(ordered, runners)
        if node.instance_id == value["instance_id"]
    ]
    require(len(matches) == 1)
    node, runner = matches[0]
    require(runner.ip in instances[0]["addresses"])
    require(
        not runner.enable_interactive_auth
        and runner._ssh_proxy_command is None
        and runner._ssh_proxy_jump is None
        and runner._docker_ssh_proxy_command is None
    )
    from sky.utils.command_runner import SSHCommandRunner, SshMode

    require(isinstance(runner, SSHCommandRunner))
    command = runner.ssh_base_command(
        ssh_mode=SshMode.NON_INTERACTIVE, port_forward=None, connect_timeout=15
    )
    # Source is immutable and public. Only the JSON stdin contains activation
    # material. Avoid SkyPilot's task/log wrapper entirely for this fixed step.
    gate = None
    if value["script"] == "hybrid_wireguard" and payload.get("role") == "node":
        # SkyPilot 0.12.3 returns from launch while task.setup runs in its job.
        # Tool presence alone cannot prove the complete pinned setup succeeded.
        gate = setup_gate(value, deadline)
    bootstrap = hybrid_bootstrap(code, gate)
    remaining = int(deadline - time.time())
    require(remaining >= 5)
    # Calculate the remaining UTC window on the node after SSH connects.
    # GNU timeout bounds the complete script process group, including nodeadm.
    remote = (
        "import os,sys,time;remaining=int(" + str(deadline) + "-time.time())-2;"
        "sys.exit(124) if remaining<1 else None;"
        "os.execvp('timeout',['timeout','--signal=TERM','--kill-after=2s',str(remaining)+'s','python3','-I','-c',"
        + repr(bootstrap)
        + "])"
    )
    command += ["sudo -n python3 -I -c " + shlex.quote(remote)]
    try:
        result = subprocess.run(
            command,
            input=json.dumps(payload).encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=remaining,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise HybridFailure("execution", "deadline_exceeded") from None
    except OSError:
        raise HybridFailure("ssh", "start_failed") from None
    if result.returncode != 0:
        stage, failure = HYBRID_FAILURES.get(
            result.returncode, ("remote", "process_failed")
        )
        raise HybridFailure(stage, failure, result.returncode)
    try:
        require(len(result.stdout) <= 16384)
        response = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise HybridFailure("response", "invalid", 0) from None
    require(
        isinstance(response, dict)
        and response.get("status")
        in {"joined", "kubelet-configured", "node-configured", "tunnel-verified"}
    )
    require(
        set(response)
        <= {
            "status",
            "managed_node_id",
            "workload_verified",
            "node_public_key",
            "kubernetes_logs_verified",
            "verified",
        }
    )
    if "managed_node_id" in response:
        require(
            isinstance(response["managed_node_id"], str)
            and re.fullmatch(r"mi-[0-9a-f]{17}", response["managed_node_id"])
        )
    if "node_public_key" in response:
        require(
            isinstance(response["node_public_key"], str)
            and len(base64.b64decode(response["node_public_key"], validate=True)) == 32
        )
    for field in ("verified", "workload_verified", "kubernetes_logs_verified"):
        if field in response:
            require(type(response[field]) is bool)
    return {
        "operation_id": value["operation_id"],
        "instance_id": value["instance_id"],
        "script": value["script"],
        "script_sha256": value["script_sha256"],
        "result": response,
    }


HYBRID_REQUEST_NAME = "adp.nebius.hybrid"
PRIVATE_KEY = Path("/home/sky/.nebius/credentials.json")
HANDLE_FIELDS = {
    "org_id",
    "workspace_id",
    "allocation_id",
    "operation_id",
    "cluster_name",
    "instance_id",
    "script",
    "script_sha256",
    "action",
    "request_id",
    "deadline",
    "binding",
}


class HybridRequestBody(RequestBody):
    # Only authenticated ciphertext enters SkyPilot's pickled request storage.
    public: dict
    sealed_input: str

    def to_kwargs(self):
        return {"public": self.public, "sealed_input": self.sealed_input}


def validate_handle(public, *, submitting=False):
    require(isinstance(public, dict) and set(public) == HANDLE_FIELDS)
    scope(public)
    identifier(public["request_id"])
    require(
        isinstance(public["instance_id"], str)
        and re.fullmatch(
            (
                r"i-[0-9a-f]{17}"
                if public.get("binding", {}).get("provider") == "aws"
                else r"computeinstance-[a-zA-Z0-9]{8,64}"
            ),
            public["instance_id"],
        )
    )
    require(public["script"] in {"hybrid_node", "hybrid_wireguard"})
    require(
        public["action"]
        in (
            {"join", "finalize"}
            if public["script"] == "hybrid_node"
            else {"add", "verify"}
        )
    )
    manifest = json.loads((ROOT / "hybrid/manifest.json").read_bytes())
    require(public["script_sha256"] == manifest[public["script"]])
    require(type(public["deadline"]) is int and public["deadline"] > 0)
    if submitting:
        require(time.time() < public["deadline"] <= time.time() + 900)
    binding = public["binding"]
    if isinstance(binding, dict) and binding.get("provider") == "aws":
        from aws_hybrid_backend import validate_binding

        validate_binding(binding)
        return
    require(
        isinstance(binding, dict)
        and set(binding)
        == {"provider", "credential_id", "tenant_id", "project_id", "region"}
    )
    require(
        binding["provider"] == "nebius"
        and {k: binding[k] for k in ("credential_id", "tenant_id", "project_id")}
        == selected_connection()
    )
    require(
        isinstance(binding["region"], str)
        and re.fullmatch(r"[a-z][a-z0-9-]{1,63}", binding["region"])
    )


def wrapping_key():
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    # Reuse the already mounted backend-only key; no new key store or broker.
    with PRIVATE_KEY.open("rb") as stream:
        raw = stream.read(65537)
    require(0 < len(raw) <= 65536)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"adp-superplane-nebius-hybrid-request-v1",
    ).derive(raw)


def request_wrapping_key(public):
    if public["binding"]["provider"] == "aws":
        from aws_hybrid_backend import wrapping_key as aws_key

        return aws_key(public)
    return wrapping_key()


def request_name(public):
    return (
        "adp.aws.hybrid"
        if public["binding"]["provider"] == "aws"
        else HYBRID_REQUEST_NAME
    )


def associated_data(public):
    return json.dumps(public, sort_keys=True, separators=(",", ":")).encode()


def seal_input(payload, public):
    import os
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    nonce = os.urandom(12)
    encrypted = AESGCM(request_wrapping_key(public)).encrypt(
        nonce, json.dumps(payload).encode(), associated_data(public)
    )
    return base64.b64encode(nonce + encrypted).decode()


def execute_hybrid_request(public, sealed_input):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        validate_handle(public)
        require(time.time() < public["deadline"])
        aws_binding = (
            public["binding"] if public["binding"]["provider"] == "aws" else None
        )
        if aws_binding is not None:
            from aws_hybrid_backend import Provider as AWSProvider

            observed = AWSProvider(aws_binding).identity()
        else:
            observed = Provider().identity()
        require({k: observed[k] for k in public["binding"]} == public["binding"])
        raw = base64.b64decode(sealed_input, validate=True)
        require(28 < len(raw) <= 98304)
        payload = json.loads(
            AESGCM(request_wrapping_key(public)).decrypt(
                raw[:12], raw[12:], associated_data(public)
            )
        )
        require(payload.get("action") == public["action"])
        value = {
            k: public[k]
            for k in (
                "org_id",
                "workspace_id",
                "allocation_id",
                "operation_id",
                "cluster_name",
                "instance_id",
                "script",
                "script_sha256",
            )
        }
        value["input"] = payload
        if aws_binding is not None:
            return hybrid_action(value, public["deadline"], aws_binding=aws_binding)
        return hybrid_action(value, public["deadline"])
    except HybridFailure as exc:
        # Keep the existing native error/log channel and status response contract.
        # Reconstruct from validated fields; never propagate a subprocess exception.
        safe = HybridFailure(exc.stage, exc.code, exc.exit_code)
        raise Refusal(str(safe)) from None
    except Exception:
        # The existing request worker persists errors/logs; expose no private input.
        raise Refusal(
            "Hybrid request incomplete; reconcile the original instance and request"
        ) from None


def original_request_matches(original, public):
    from sky.server import constants

    require(original.name == constants.REQUEST_NAME_PREFIX + request_name(public))
    require(
        isinstance(original.request_body, HybridRequestBody)
        and original.request_body.public == public
    )
    require(
        original.cluster_name == public["cluster_name"] and not original.should_retry
    )


async def submit_hybrid_request(value, request):
    from sky.server.requests import executor, requests as requests_lib

    require(
        isinstance(value, dict) and set(value) == HANDLE_FIELDS - {"action"} | {"input"}
    )
    public = {k: v for k, v in value.items() if k != "input"}
    public["action"] = value["input"].get("action")
    validate_handle(public, submitting=True)
    step = {
        k: value[k]
        for k in (
            "org_id",
            "workspace_id",
            "allocation_id",
            "operation_id",
            "cluster_name",
            "instance_id",
            "script",
            "script_sha256",
            "input",
        )
    }
    script_input(step)
    original = await requests_lib.get_request_async(public["request_id"])
    if original is not None:
        original_request_matches(original, public)
        return public  # Original request only; never enqueue it a second time.
    body = HybridRequestBody(
        public=public,
        sealed_input=seal_input(value["input"], public),
        env_vars={
            "SKYPILOT_USER_ID": hashlib.sha256(
                public["cluster_name"].encode()
            ).hexdigest()[:8],
            "SKYPILOT_USER": "superplane-executor",
        },
        entrypoint="adp-aws-hybrid"
        if public["binding"]["provider"] == "aws"
        else "adp-nebius-hybrid",
        entrypoint_command="adp-aws-hybrid"
        if public["binding"]["provider"] == "aws"
        else "adp-nebius-hybrid",
        override_skypilot_config={},
        override_skypilot_config_path=None,
    )
    require(time.time() < public["deadline"])
    await executor.schedule_request_async(
        public["request_id"],
        request_name=request_name(public),
        request_body=body,
        func=execute_hybrid_request,
        request_cluster_name=public["cluster_name"],
        schedule_type=requests_lib.ScheduleType.LONG,
        retryable=False,
        auth_user=request.state.auth_user,
    )
    return public


async def hybrid_request_status(public):
    from sky.server.requests import requests as requests_lib

    validate_handle(public)
    original = await requests_lib.get_request_async(public["request_id"])
    if original is None:
        return {"handle": public, "status": "NOT_FOUND", "result": None}
    original_request_matches(original, public)
    status = original.status.value
    require(
        status in {"PENDING", "WAITING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED"}
    )
    result = original.return_value if status == "SUCCEEDED" else None
    if result is not None:
        require(
            isinstance(result, dict)
            and set(result)
            == {"operation_id", "instance_id", "script", "script_sha256", "result"}
        )
        require(
            all(
                result[k] == public[k]
                for k in ("operation_id", "instance_id", "script", "script_sha256")
            )
        )
    # Never return request body, sealed input, exception details or log content.
    return {"handle": public, "status": status, "result": result}


class NebiusBackendPlugin(BasePlugin):
    load_contexts = frozenset({PluginContext.UVICORN})

    def install(self, extension_context):
        from fastapi import HTTPException, Request
        from starlette.concurrency import run_in_threadpool

        app = extension_context.app

        async def call(request, function):
            try:
                require(not request.url.query)
                body = bytearray()
                async for part in request.stream():
                    body.extend(part)
                    require(len(body) <= MAX_BODY)
                return await run_in_threadpool(function, json.loads(body))
            except Exception:
                # Neither SDK errors nor input validation values enter responses.
                raise HTTPException(
                    409,
                    "Nebius operation incomplete; inspect original operation metadata",
                ) from None

        async def identity():
            try:
                return await run_in_threadpool(lambda: Provider().identity())
            except Exception:
                raise HTTPException(503, "Nebius identity unavailable") from None

        async def read_inventory(request: Request):
            return await call(request, inventory)

        async def action(request: Request):
            try:
                require(not request.url.query)
                body = await request.body()
                require(len(body) <= MAX_BODY)
                return await submit_hybrid_request(json.loads(body), request)
            except Exception:
                raise HTTPException(
                    409, "Hybrid submission uncertain; inspect original request ID"
                ) from None

        async def action_status(request: Request):
            try:
                require(not request.url.query)
                body = await request.body()
                require(len(body) <= 8192)
                return await hybrid_request_status(json.loads(body))
            except Exception:
                raise HTTPException(
                    409, "Original hybrid request status unavailable"
                ) from None

        app.add_api_route(PREFIX + "/identity", identity, methods=["GET"])
        app.add_api_route(PREFIX + "/inventory", read_inventory, methods=["POST"])
        app.add_api_route(PREFIX + "/hybrid-action", action, methods=["POST"])
        app.add_api_route(
            PREFIX + "/hybrid-action-status", action_status, methods=["POST"]
        )
