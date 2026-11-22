"""Injected into an existing ADP pod by connect.py; never carries operator keys."""

import base64
import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
from urllib.parse import quote, urlsplit


class ProbeFailure(Exception):
    """Fixed local diagnostic text, never raw provider exception content."""


def probe(config):
    import boto3
    from botocore.config import Config
    from botocore.signers import RequestSigner

    stages = []
    stage = "dns"
    try:
        hostname = urlsplit(config["target_endpoint"]).hostname
        addresses = {
            x[4][0] for x in socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        }
        if not addresses or not addresses.issubset(set(config["expected_ips"])):
            raise ProbeFailure(
                "DNS does not resolve exclusively to this connection's endpoint"
            )
        stages.append(stage)
        stage = "tls"
        ctx = ssl.create_default_context(
            cadata=base64.b64decode(config["target_ca"]).decode()
        )
        # Connect to a verified endpoint IP, preserving the original EKS SNI/Host.
        sock = ctx.wrap_socket(
            socket.create_connection((sorted(addresses)[0], 443), timeout=10),
            server_hostname=hostname,
        )
        sock.close()
        stages.append(stage)
        stage = "runtime_identity"
        session = boto3.Session(region_name=config["region"])
        sdk = Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 1})
        if config.get("runtime_role_arn"):
            credentials = session.client("sts", config=sdk).assume_role(
                RoleArn=config["runtime_role_arn"],
                RoleSessionName="superplane-connectivity-probe",
                DurationSeconds=900,
            )["Credentials"]
            session = boto3.Session(
                aws_access_key_id=credentials["AccessKeyId"],
                aws_secret_access_key=credentials["SecretAccessKey"],
                aws_session_token=credentials["SessionToken"],
                region_name=config["region"],
            )
        sts = session.client("sts", config=sdk)
        sts.get_caller_identity()
        cluster = config["target_cluster_arn"].split("/")[-1]
        signer = RequestSigner(
            sts.meta.service_model.service_id,
            config["region"],
            "sts",
            "v4",
            session.get_credentials(),
            session.events,
        )
        url = signer.generate_presigned_url(
            {
                "method": "GET",
                "url": f"https://sts.{config['region']}.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15",
                "body": {},
                "headers": {"x-k8s-aws-id": cluster},
                "context": {},
            },
            region_name=config["region"],
            expires_in=60,
            operation_name="",
        )
        token = "k8s-aws-v1." + base64.urlsafe_b64encode(url.encode()).decode().rstrip(
            "="
        )
        stages.append(stage)

        def get(path):
            c = http.client.HTTPSConnection(hostname, timeout=15, context=ctx)
            c.sock = ctx.wrap_socket(
                socket.create_connection((sorted(addresses)[0], 443), timeout=10),
                server_hostname=hostname,
            )
            try:
                c.request("GET", path, headers={"Authorization": "Bearer " + token})
                response = c.getresponse()
                if response.status != 200:
                    raise ProbeFailure(f"Kubernetes HTTP {response.status}")
                body = response.read(2**20 + 1)
                if len(body) > 2**20:
                    raise ProbeFailure("Response exceeds diagnostic bound")
                return body
            finally:
                c.close()

        namespace = quote(config["target_namespace"], safe="")
        stage = "kubernetes_authorized_read"
        get(f"/api/v1/namespaces/{namespace}/pods?limit=1")
        stages.append(stage)
        if config.get("node"):
            stage = "gpu_node_ready"
            node = json.loads(get("/api/v1/nodes/" + quote(config["node"], safe="")))
            ready = any(
                x["type"] == "Ready" and x["status"] == "True"
                for x in node["status"]["conditions"]
            )
            gpu = int(node["status"].get("allocatable", {}).get("nvidia.com/gpu", "0"))
            if not ready or gpu < 1:
                raise ProbeFailure(
                    "Selected node is not Ready with an allocatable NVIDIA GPU"
                )
            stages.append(stage)
        if config.get("target_pod"):
            pod_path = f"/api/v1/namespaces/{namespace}/pods/{quote(config['target_pod'], safe='')}"
            stage = "target_pod_placement"
            pod = json.loads(get(pod_path))
            if not config.get("node") or pod["spec"].get("nodeName") != config["node"]:
                raise ProbeFailure(
                    "Logs/exec require a pod on the exact selected GPU node"
                )
            stages.append(stage)
            stage = "gpu_node_logs"
            container = (
                "&container=" + quote(config["target_container"], safe="")
                if config.get("target_container")
                else ""
            )
            get(pod_path + "/log?tailLines=5&limitBytes=4096" + container)
            stages.append(stage)
            stage = "gpu_node_exec"
            if shutil.which("kubectl") is None:
                raise ProbeFailure(
                    "kubectl is required in the caller pod for the optional exec check"
                )
            # Token is written only inside a private temporary directory in this
            # pod, never command arguments, stdout, the coordinator, or a receipt.
            kube = {
                "apiVersion": "v1",
                "kind": "Config",
                "clusters": [
                    {
                        "name": "target",
                        "cluster": {
                            "server": config["target_endpoint"],
                            "certificate-authority-data": config["target_ca"],
                        },
                    }
                ],
                "users": [{"name": "runtime", "user": {"token": token}}],
                "contexts": [
                    {
                        "name": "target",
                        "context": {"cluster": "target", "user": "runtime"},
                    }
                ],
                "current-context": "target",
            }
            with tempfile.TemporaryDirectory(prefix="superplane-probe-") as directory:
                path = os.path.join(directory, "config")
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w") as f:
                    json.dump(kube, f)
                command = [
                    "kubectl",
                    "--kubeconfig",
                    path,
                    "--request-timeout=15s",
                    "-n",
                    config["target_namespace"],
                    "exec",
                    config["target_pod"],
                ]
                if config.get("target_container"):
                    command += ["-c", config["target_container"]]
                command += ["--", "true"]
                env = {
                    k: v
                    for k, v in os.environ.items()
                    if k.lower() not in {"http_proxy", "https_proxy", "all_proxy"}
                }
                result = subprocess.run(
                    command,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=25,
                    check=False,
                )
                if result.returncode:
                    raise ProbeFailure("Kubernetes exec failed")
            stages.append(stage)
        return {
            "status": "passed",
            "stages": stages,
            "scope": "this caller pod and the selected existing targets only; no inference or log-forwarding proof",
        }
    except Exception as exc:
        # Do not print raw exceptions from STS, TLS, Kubernetes or subprocesses.
        return {
            "status": "failed",
            "stage": stage,
            "error_type": type(exc).__name__,
            "reason": str(exc)
            if isinstance(exc, ProbeFailure)
            else "Provider or runtime failure; inspect this stage with the runtime owner",
            "completed_stages": stages,
        }


if __name__ == "__main__":
    report = probe(globals()["CONFIG"])
    print(json.dumps(report))
    raise SystemExit(0 if report["status"] == "passed" else 1)
