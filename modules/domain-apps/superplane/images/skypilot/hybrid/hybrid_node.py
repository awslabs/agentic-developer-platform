#!/usr/bin/env python3
"""Port of AISuperPlane's nodeadm/NVIDIA steps for one already-owned GPU node.

Run on the exact provisioned node as root; read private JSON on stdin. The
original issue agent owns provider selection, activation delivery and cleanup.
There is no provider launch, IAM creation, cluster-wide change or secret output.
"""

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import uuid


STATE = Path("/var/lib/adp-superplane-hybrid")
ENVIRONMENT = Path("/etc/eks/kubelet/environment")

# Use the installed driver directly; testing CUDA must not download a model or
# require PyTorch. A separate process bounds driver initialization on bad hosts.
CUDA_PROBE = """
import ctypes as c, json, sys
try:
    driver = c.CDLL('libcuda.so.1')
    def call(name, *args):
        result = getattr(driver, name)(*args)
        if result:
            raise RuntimeError(f'{name}: CUDA error {result}')
    call('cuInit', 0)
    count = c.c_int()
    call('cuDeviceGetCount', c.byref(count))
    if count.value != int(sys.argv[1]):
        raise RuntimeError(f'CUDA sees {count.value} GPUs; expected {sys.argv[1]}')
    for index in range(count.value):
        device, context, memory = c.c_int(), c.c_void_p(), c.c_uint64()
        call('cuDeviceGet', c.byref(device), index)
        call('cuDevicePrimaryCtxRetain', c.byref(context), device)
        try:
            call('cuCtxSetCurrent', context)
            call('cuMemAlloc_v2', c.byref(memory), c.c_size_t(4096))
            try:
                call('cuMemsetD8_v2', memory, 0, c.c_size_t(4096))
                call('cuCtxSynchronize')
            finally:
                call('cuMemFree_v2', memory)
        finally:
            call('cuDevicePrimaryCtxRelease', device)
    print(json.dumps({'ready': True, 'gpu_count': count.value}))
except Exception as error:
    print(json.dumps({'ready': False, 'reason': str(error)}))
    sys.exit(1)
"""


class Refusal(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise Refusal(message)


def run(arguments, *, timeout=300, capture=False):
    result = subprocess.run(
        arguments,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )
    require(
        result.returncode == 0, "Node command failed; inspect its local service logs"
    )
    return result.stdout.decode().strip() if capture else None


def private_write(path, value):
    descriptor = os.open(
        path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "w") as output:
        output.write(json.dumps(value))
        output.flush()
        os.fsync(output.fileno())


def nodeadm_capture(command, descriptor, limit, *, timeout=600):
    """Drain both streams with a bounded tail and the original join deadline."""
    tail, total = b"", 0
    with subprocess.Popen(
        command,
        pass_fds=(descriptor,),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return tail, total, None, "deadline_exceeded"
                    if not selector.select(remaining):
                        continue
                    chunk = os.read(process.stdout.fileno(), 8192)
                    if not chunk:
                        try:
                            code = process.wait(
                                timeout=max(0.001, deadline - time.monotonic())
                            )
                        except subprocess.TimeoutExpired:
                            return tail, total, None, "deadline_exceeded"
                        return (
                            tail,
                            total,
                            code,
                            "succeeded" if code == 0 else "command_failed",
                        )
                    total += len(chunk)
                    tail = (tail + chunk)[-limit:]
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()


def nodeadm_init(command, descriptor, value):
    """Keep a private redacted diagnostic tail; never forward nodeadm output."""
    path = STATE / (value["operation_id"] + ".nodeadm-init.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as log:
        private = {
            encoded.encode()
            for key in ("activation_id", "activation_code")
            for encoded in (
                value[key],
                json.dumps(value[key])[1:-1],
                json.dumps(value[key], ensure_ascii=False)[1:-1],
            )
        }
        boundary = max(map(len, private))
        limit = 65536 + 2 * boundary
        output, total, returncode, status = b"", 0, None, "start_failed"
        try:
            output, total, returncode, status = nodeadm_capture(
                command, descriptor, limit
            )
        except OSError:
            pass
        # Redact full secrets before trimming. If the bounded buffer starts inside
        # a secret, drop its entire possible suffix as well; never persist raw output.
        for secret in sorted(private, key=len, reverse=True):
            output = output.replace(secret, b"[REDACTED]")
        if total > limit:
            output = output[boundary:]
        json.dump(
            {
                "operation_id": value["operation_id"],
                "stage": "nodeadm_init",
                "status": status,
                "exit_code": returncode,
                "output": output[-65536:].decode("utf-8", errors="replace"),
                "truncated": total > 65536,
            },
            log,
        )
        log.flush()
        os.fsync(log.fileno())
    require(
        status == "succeeded",
        "nodeadm init failed; inspect its private operation diagnostic on this node",
    )


def nodeadm_environment(content, node_ip):
    """Correct nodeadm's actual environment file, preserving unrelated flags."""
    address = str(ipaddress.IPv4Address(node_ip))
    lines = content.splitlines(keepends=True)
    indexes = [
        i
        for i, line in enumerate(lines)
        if re.match(r"^\s*NODEADM_KUBELET_ARGS=", line)
    ]
    require(len(indexes) == 1, "Expected one NODEADM_KUBELET_ARGS assignment")
    index = indexes[0]
    raw = lines[index].split("=", 1)[1].strip()
    require(
        not any(c in raw for c in ("$", "`", "\\")),
        "Unsupported shell syntax in kubelet environment",
    )
    values = shlex.split(raw)
    require(len(values) == 1, "Kubelet arguments must be a quoted value")
    arguments = shlex.split(values[0])
    retained, found, cursor = [], 0, 0
    while cursor < len(arguments):
        arg = arguments[cursor]
        if arg == "--node-ip":
            found += 1
            cursor += 1
            require(
                cursor < len(arguments) and not arguments[cursor].startswith("--"),
                "Incomplete node-ip flag",
            )
        elif arg.startswith("--node-ip="):
            found += 1
        else:
            retained.append(arg)
        cursor += 1
    require(found <= 1, "Ambiguous node-ip flags")
    retained.append("--node-ip=" + address)
    require(
        all(re.fullmatch(r"[A-Za-z0-9_./,:=@%+\-]+", arg) for arg in retained),
        "Unsupported kubelet flag syntax",
    )
    lines[index] = 'NODEADM_KUBELET_ARGS="' + " ".join(retained) + '"\n'
    return "".join(lines)


def validate(value):
    require(isinstance(value, dict), "Private node input must be a JSON object")
    require(
        str(uuid.UUID(value["operation_id"])) == value["operation_id"],
        "An original operation UUID is required",
    )
    require(value["action"] in {"join", "finalize"}, "Choose join or finalize")
    address = ipaddress.IPv4Address(value["gateway_node_ip"])
    require(
        address in ipaddress.IPv4Network(value["gateway_vpc_cidr"]),
        "Advertised node IP is outside the gateway VPC",
    )
    require(
        value["network_mode"] == "wireguard-dnat",
        "This port supports the original WireGuard DNAT topology",
    )
    skips = value.get("nodeadm_validation_skips", [])
    require(
        isinstance(skips, list)
        and len(set(skips)) == len(skips)
        and set(skips) <= {"cni-validation", "node-ip-validation"},
        "Unsupported nodeadm validation skip",
    )
    networks = [ipaddress.IPv4Network(cidr) for cidr in value["eks_remote_node_cidrs"]]
    require(networks, "Read the actual EKS remote-node CIDRs before joining")
    if not any(address in network for network in networks):
        require(
            "node-ip-validation" in skips,
            "DNAT advertises a gateway VPC IP outside the remote-node CIDRs; select its documented node-ip-validation exception explicitly",
        )
    return value


def managed_id():
    value = json.loads(Path("/var/lib/amazon/ssm/registration").read_text())
    result = value.get("ManagedInstanceID", "")
    require(
        re.fullmatch(r"mi-[0-9a-f]{17}", result),
        "SSM managed-node identity unavailable",
    )
    return result, value.get("Region")


def fabric_manager():
    """Install the exact driver-matched NVIDIA package on NVSwitch hosts."""
    # AWS images can bind the NVSwitch PCI driver before its character devices
    # exist. Fabric Manager startup creates those files; do not depend on them.
    if not (
        list(Path("/dev").glob("nvidia-nvswitch[0-9]*"))
        or list(Path("/sys/bus/pci/drivers/nvidia-nvswitch").glob("????:??:??.?"))
    ):
        return False
    versions = set(
        run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
            capture=True,
        ).splitlines()
    )
    require(len(versions) == 1, "NVSwitch GPU driver versions differ")
    driver = versions.pop().strip()
    require(
        re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", driver), "Unknown NVIDIA driver version"
    )
    package = "nvidia-fabricmanager-" + driver.split(".")[0]
    version = driver + "-1"
    installed = subprocess.run(
        ["dpkg-query", "-W", "-f=${Status} ${Version}", package],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if (
        installed.returncode != 0
        or installed.stdout.strip() != "install ok installed " + version
    ):
        release = dict(
            line.split("=", 1)
            for line in Path("/etc/os-release").read_text().splitlines()
            if "=" in line
        )
        ubuntu = release.get("VERSION_ID", "").strip('"')
        require(
            release.get("ID", "").strip('"') == "ubuntu"
            and ubuntu in {"22.04", "24.04"}
            and run(["dpkg", "--print-architecture"], capture=True) == "amd64",
            "Automatic Fabric Manager installation requires Ubuntu 22.04/24.04 amd64",
        )
        filename = package + "_" + version + "_amd64.deb"
        url = (
            "https://developer.download.nvidia.com/compute/cuda/repos/ubuntu"
            + ubuntu.replace(".", "")
            + "/x86_64/"
            + filename
        )
        with tempfile.TemporaryDirectory(prefix="adp-fabric-") as directory:
            path = str(Path(directory) / filename)
            run(
                [
                    "curl",
                    "--fail",
                    "--location",
                    "--max-time",
                    "120",
                    "--output",
                    path,
                    url,
                ],
                timeout=130,
            )
            require(
                run(["dpkg-deb", "-f", path, "Package"], capture=True) == package
                and run(["dpkg-deb", "-f", path, "Version"], capture=True) == version,
                "Fabric Manager package differs from the running driver",
            )
            run(["dpkg", "--install", path], timeout=120)
    run(["systemctl", "enable", "--now", "nvidia-fabricmanager"], timeout=60)
    # Restart only this node-local prerequisite, before kubelet starts workloads.
    run(["systemctl", "restart", "nvidia-fabricmanager"], timeout=60)
    return True


def prepare_gpu_runtime(expected):
    # DLAMIs may already have a healthy driver/fabric stack, with different
    # package naming. Verify it before changing any installed prerequisite.
    fabric = None
    deadline = time.monotonic() + 120
    report = {"reason": "CUDA probe has not completed"}
    while True:
        remaining = deadline - time.monotonic()
        require(
            remaining > 0,
            "GPU runtime is not ready after preparation: "
            + report.get("reason", "CUDA probe failed"),
        )
        try:
            result = subprocess.run(
                [sys.executable, "-c", CUDA_PROBE, str(expected)],
                capture_output=True,
                text=True,
                timeout=min(20, remaining),
            )
            report = json.loads(result.stdout)
        except (subprocess.TimeoutExpired, ValueError):
            result = None
            report = {
                "ready": False,
                "reason": "CUDA probe timed out or returned no result",
            }
        if (
            result is not None
            and result.returncode == 0
            and report.get("ready") is True
        ):
            return {
                "ready": True,
                "gpu_count": expected,
                "fabric_manager": bool(fabric),
            }
        if fabric is None:
            fabric = fabric_manager()
            deadline = time.monotonic() + 120
        time.sleep(min(5, max(0, deadline - time.monotonic())))


def join(value):
    require(
        re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", value["cluster_name"]),
        "Invalid EKS cluster name",
    )
    require(
        re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", value["region"]), "Invalid EKS region"
    )
    require(
        str(uuid.UUID(value["activation_id"])) == value["activation_id"],
        "Invalid SSM activation ID",
    )
    require(
        isinstance(value["activation_code"], str)
        and 1 <= len(value["activation_code"]) <= 256,
        "A private SSM activation code is required",
    )
    binary = Path("/usr/local/bin/nodeadm")
    require(
        binary.is_file()
        and binary.stat().st_uid == 0
        and binary.stat().st_mode & 0o022 == 0,
        "Install the approved nodeadm binary before joining",
    )
    require(
        re.fullmatch(r"[a-f0-9]{64}", value["nodeadm_sha256"])
        and hashlib.sha256(binary.read_bytes()).hexdigest() == value["nodeadm_sha256"],
        "Pinned nodeadm binary differs",
    )
    require(
        not Path("/var/lib/amazon/ssm/registration").exists(),
        "This node already has an SSM identity; inspect the original join instead of registering again",
    )
    gpu_lines = run(
        ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"], capture=True
    ).splitlines()
    require(
        type(value["expected_gpus"]) is int
        and 1 <= value["expected_gpus"] <= 16
        and len(gpu_lines) == value["expected_gpus"],
        "Actual GPU count differs from the approved allocation",
    )
    run(["nvidia-ctk", "--version"], timeout=15)
    # Fail before registering the node or downloading any model; nvidia-smi
    # visibility alone does not establish usable CUDA (notably on NVSwitch).
    gpu_runtime = prepare_gpu_runtime(value["expected_gpus"])
    marker = STATE / (value["operation_id"] + ".json")
    public = {
        key: value[key]
        for key in ("operation_id", "cluster_name", "region", "gateway_node_ip")
    }
    private_write(
        marker, {**public, "status": "initializing", "gpu_runtime": gpu_runtime}
    )
    config = {
        "apiVersion": "node.eks.aws/v1alpha1",
        "kind": "NodeConfig",
        "spec": {
            "cluster": {"name": value["cluster_name"], "region": value["region"]},
            "hybrid": {
                "ssm": {
                    "activationId": value["activation_id"],
                    "activationCode": value["activation_code"],
                }
            },
            "kubelet": {
                "flags": [
                    "--node-ip=" + value["gateway_node_ip"],
                    # Serving/batch pods already tolerate this taint. Register
                    # with it so platform services never land on temporary GPUs.
                    "--register-with-taints=eks.amazonaws.com/compute-type=hybrid:NoSchedule",
                ]
            },
        },
    }
    descriptor = os.memfd_create("hybrid-node-config", os.MFD_CLOEXEC)
    try:
        os.write(descriptor, json.dumps(config).encode())
        os.lseek(descriptor, 0, os.SEEK_SET)
        command = [
            str(binary),
            "init",
            "--config-source",
            f"file:///proc/self/fd/{descriptor}",
        ]
        for skip in value.get("nodeadm_validation_skips", []):
            command.extend(["--skip", skip])
        nodeadm_init(command, descriptor, value)
    finally:
        os.close(descriptor)
    identifier, region = managed_id()
    require(region == value["region"], "Joined SSM region differs from EKS")
    # nodeadm installs containerd without the NVIDIA default runtime. This is the
    # concrete correction recorded in upstream successful Nebius issue #44.
    run(
        [
            "nvidia-ctk",
            "runtime",
            "configure",
            "--runtime=containerd",
            "--set-as-default",
        ]
    )
    run(["systemctl", "restart", "containerd"])
    return {
        "status": "joined",
        "managed_node_id": identifier,
        "workload_verified": False,
    }


def finalize(value):
    identifier, region = managed_id()
    require(
        identifier == value["managed_node_id"] and region == value["region"],
        "Expected joined SSM identity differs",
    )
    marker = json.loads((STATE / (value["operation_id"] + ".json")).read_text())
    require(
        marker["gateway_node_ip"] == value["gateway_node_ip"]
        and marker["region"] == region,
        "Original node binding differs",
    )
    addresses = json.loads(run(["ip", "-j", "address", "show"], capture=True))
    require(
        any(
            item.get("local") == value["gateway_node_ip"]
            for interface in addresses
            for item in interface.get("addr_info", [])
        ),
        "Configure the WireGuard dummy address before finalizing",
    )
    original = ENVIRONMENT.read_text()
    updated = nodeadm_environment(original, value["gateway_node_ip"])
    require(ENVIRONMENT.read_text() == original, "Kubelet configuration changed")
    temporary = ENVIRONMENT.with_name("environment.adp-" + value["operation_id"])
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "w") as stream:
        stream.write(updated)
    os.replace(temporary, ENVIRONMENT)
    run(["systemctl", "restart", "kubelet"])
    return {
        "status": "kubelet-configured",
        "managed_node_id": identifier,
        "workload_verified": False,
    }


def main():
    try:
        require(os.geteuid() == 0, "Execute on the owned GPU node as root")
        raw = sys.stdin.buffer.read(65537)
        require(0 < len(raw) <= 65536, "Private node input size is invalid")
        value = validate(json.loads(raw))
        STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
        require(
            not STATE.is_symlink()
            and STATE.stat().st_uid == 0
            and stat.S_IMODE(STATE.stat().st_mode) == 0o700,
            "Private node state ownership differs",
        )
        result = join(value) if value["action"] == "join" else finalize(value)
        print(json.dumps(result))
        return 0
    except Refusal as exc:
        print(json.dumps({"status": "incomplete", "message": str(exc)}))
        return 2
    except Exception:
        # nodeadm/provider diagnostics may contain activation material.
        print(
            json.dumps(
                {
                    "status": "incomplete",
                    "message": "Hybrid node step failed; inspect this original node's private logs and identity",
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
