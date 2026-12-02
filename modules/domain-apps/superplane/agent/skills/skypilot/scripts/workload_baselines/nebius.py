"""Pinned, finite workload fixtures for the original Nebius acceptance cases."""

import argparse
import ipaddress
import json

PYTORCH = "nvcr.io/nvidia/pytorch@sha256:f47441c102a810a27758b0b6274d46012ac15fd467119b2e1f0467be82bc8af3"
VLLM = "docker.io/vllm/vllm-openai@sha256:c32358ebfc115d56ade2acfdbcd00df5b115417dbd6006547c88f07e2b39de06"
MODEL = "Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8"
MODEL_REVISION = "dcaee4d4dfc5ee71ad501f01f530e5652438fde0"
GPU_CODE = "import torch,json;assert torch.cuda.device_count()==1;d=torch.cuda.get_device_properties(0);assert 'H100' in d.name and d.total_memory>75*2**30;x=torch.ones((16,16),device='cuda');y=x@x;assert bool((y==16).all());print('ADP_GPU_RESULT '+json.dumps(dict(gpus=1,device=d.name,sum=float(y.sum()),passed=True)))"
QWEN_CODE = (
    "export HOME=/tmp HF_HOME=/tmp/hf XDG_CACHE_HOME=/tmp/cache;"
    "python3 -m vllm.entrypoints.openai.api_server --model "
    + MODEL
    + " --revision "
    + MODEL_REVISION
    + " --host 127.0.0.1 --port 8000 --max-model-len 32768 --gpu-memory-utilization .90 --dtype auto --enforce-eager --enable-auto-tool-choice --tool-call-parser qwen3_coder >/tmp/vllm.log 2>&1 & p=$!;"
    "trap 'kill $p 2>/dev/null; wait $p 2>/dev/null' EXIT;"
    "for i in $(seq 1 360);do if ! kill -0 $p 2>/dev/null;then "
    "printf '%s\\n' 'ADP_QWEN_SERVER_EXITED' >&2;tail -c 16384 /tmp/vllm.log >&2;exit 1;fi;"
    "test ! -f /tmp/adp-model-verification.ok || exit 0;sleep 5;done;exit 1"
)
NCCL_CODE = """import os,json,time,socket,datetime as t,torch,torch.distributed as d
os.environ['NCCL_IB_DISABLE']='1';os.environ['NCCL_SOCKET_IFNAME']='eth0'
p='/tmp/adp-rendezvous.json';end=time.time()+600
while not os.path.exists(p) and time.time()<end:time.sleep(1)
v=json.load(open(p));r=int(os.environ['JOB_COMPLETION_INDEX']);a=v['pod_ips'];assert r in (0,1) and len(set(a))==2 and a[r]==socket.gethostbyname(socket.gethostname())
assert torch.cuda.device_count()==1 and 'H100' in torch.cuda.get_device_name(0)
d.init_process_group('nccl',init_method='tcp://'+a[0]+':29500',rank=r,world_size=2,timeout=t.timedelta(seconds=180))
x=torch.ones((1024,1024),device='cuda')*r;d.all_reduce(x);assert bool((x==1).all())
print('ADP_NCCL_RESULT '+json.dumps(dict(rank=r,world=2,backend=d.get_backend(),sum=float(x.sum()),passed=True)),flush=True);d.destroy_process_group()
"""


def workload(case):
    if case not in {"gpu", "qwen", "nccl"}:
        raise ValueError("Choose gpu, qwen or nccl")
    code = {"gpu": GPU_CODE, "qwen": QWEN_CODE, "nccl": NCCL_CODE}[case]
    return {
        "image": VLLM if case == "qwen" else PYTORCH,
        "command": ["bash", "-c"] if case == "qwen" else ["python3", "-c"],
        "args": [code],
        "gpu_count": 1,
        "cpu": "4",
        "memory": "128Gi" if case == "qwen" else "16Gi",
        "kind": "batch",
        "port": None,
        "auth_secret": None,
    }


def recommendations(case):
    workload(case)
    return {
        "node_count": 2 if case == "nccl" else 1,
        "cpus": 16,
        "memory_gb": 200 if case == "qwen" else 64,
        "disk_size": 200,
        "max_runtime_seconds": 3600 if case == "qwen" else 2400,
        "spot": False,
        **({"batch_parallelism": 2} if case == "nccl" else {}),
    }


def owned_pods(job, pods, owned_nodes, expected_node_uids, *, count, succeeded=False):
    """Join actual Job/Pod/Node observations, never node labels or log claims alone."""
    if len(pods) != count or len(owned_nodes) < count:
        raise ValueError("Expected exact Job pod count and owned node observations")
    selected = {}
    for pod in pods:
        owners = pod["metadata"].get("ownerReferences", [])
        if not any(
            o.get("uid") == job["metadata"]["uid"]
            and o.get("kind") == "Job"
            and o.get("controller") is True
            for o in owners
        ):
            raise ValueError("Pod is not owned by the original Job UID")
        annotations = pod["metadata"].get("annotations", {})
        if count > 1 and "batch.kubernetes.io/job-completion-index" not in annotations:
            raise ValueError(
                "Indexed pods must carry their controller completion index"
            )
        index = int(annotations.get("batch.kubernetes.io/job-completion-index", "0"))
        if index not in range(count) or index in selected:
            raise ValueError("Expected unique original Job completion indexes")
        node_name = pod["spec"]["nodeName"]
        node = owned_nodes.get(node_name)
        if (
            not node
            or node["metadata"]["name"] != node_name
            or node["metadata"].get("uid") != expected_node_uids.get(node_name)
        ):
            raise ValueError("Pod did not land on an exact owned node")
        if not any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in node.get("status", {}).get("conditions", [])
        ):
            raise ValueError("Owned node is not currently Ready")
        if (
            str(node.get("status", {}).get("allocatable", {}).get("nvidia.com/gpu"))
            != "1"
        ):
            raise ValueError("Owned node does not advertise exactly one GPU")
        if not succeeded and pod.get("status", {}).get("phase") != "Running":
            raise ValueError("Wait for both original pods to run before rendezvous")
        if succeeded and pod.get("status", {}).get("phase") != "Succeeded":
            raise ValueError("Both original pods must complete successfully")
        address = str(ipaddress.IPv4Address(pod["status"]["podIP"]))
        selected[index] = {
            "pod_name": pod["metadata"]["name"],
            "pod_uid": pod["metadata"]["uid"],
            "pod_ip": address,
            "node_name": node_name,
            "node_uid": node["metadata"]["uid"],
        }
    if len({v["node_uid"] for v in selected.values()}) != count:
        raise ValueError("Ranks must run on distinct owned node UIDs")
    return [selected[i] for i in range(count)]


def rendezvous(job, pods, owned_nodes, expected_node_uids):
    ordered = owned_pods(job, pods, owned_nodes, expected_node_uids, count=2)
    if len({p["pod_ip"] for p in ordered}) != 2:
        raise ValueError("Expected two distinct pod IPs")
    return {
        "job_uid": job["metadata"]["uid"],
        "pod_ips": [p["pod_ip"] for p in ordered],
        "pod_uids": [p["pod_uid"] for p in ordered],
        "node_uids": [p["node_uid"] for p in ordered],
    }


def result_line(log, prefix):
    lines = [
        line[len(prefix) :] for line in log.splitlines() if line.startswith(prefix)
    ]
    if len(lines) != 1:
        raise ValueError("Expected one unambiguous actual workload result")
    value = json.loads(lines[0])
    if not isinstance(value, dict):
        raise ValueError("Workload result is not an object")
    return value


def verify_gpu(log):
    value = result_line(log, "ADP_GPU_RESULT ")
    if (
        set(value) != {"gpus", "device", "sum", "passed"}
        or value["gpus"] != 1
        or "H100" not in value["device"]
        or value["sum"] != 4096
        or value["passed"] is not True
    ):
        raise ValueError("Actual single H100 CUDA computation did not pass")
    return value


def verify_nccl(job, pods, owned_nodes, expected_node_uids, logs_by_pod_uid):
    ordered = owned_pods(
        job, pods, owned_nodes, expected_node_uids, count=2, succeeded=True
    )
    if job.get("status", {}).get("succeeded") != 2:
        raise ValueError("Indexed Job did not complete both ranks")
    results = []
    for rank, pod in enumerate(ordered):
        value = result_line(logs_by_pod_uid[pod["pod_uid"]], "ADP_NCCL_RESULT ")
        if value != {
            "rank": rank,
            "world": 2,
            "backend": "nccl",
            "sum": 1048576.0,
            "passed": True,
        }:
            raise ValueError("Both actual ranks must pass the expected NCCL reduction")
        results.append({**pod, **value})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True, choices=["gpu", "qwen", "nccl"])
    args = parser.parse_args()
    print(
        json.dumps(
            {
                "workload": workload(args.case),
                "recommended": recommendations(args.case),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()


def rendezvous_command(value):
    """A bounded public-only exec command; publish a complete file atomically."""
    code = "import json,os,sys;v=json.loads(sys.argv[1]);assert len(v['pod_ips'])==2 and len(set(v['pod_ips']))==2;p='/tmp/adp-rendezvous.json';q=p+'.new';f=os.open(q,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600);os.write(f,json.dumps(v).encode());os.fsync(f);os.close(f);os.link(q,p);os.unlink(q)"
    return ["python3", "-c", code, json.dumps(value, separators=(",", ":"))]


def qwen_probe_command():
    """Ship reviewed probe source through exec, outside the sealed Job plan."""
    import base64
    import zlib
    from pathlib import Path

    source = Path(__file__).with_name("qwen_probe.py").read_bytes()
    encoded = base64.b64encode(zlib.compress(source, 9)).decode()
    return [
        "python3",
        "-c",
        "import base64,zlib;exec(compile(zlib.decompress(base64.b64decode('"
        + encoded
        + "')),'<approved-qwen-probe>','exec'))",
    ]
