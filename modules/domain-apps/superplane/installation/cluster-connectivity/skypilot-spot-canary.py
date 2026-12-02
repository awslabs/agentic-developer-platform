#!/usr/bin/env python3
"""One bounded operator canary through the installed authenticated SkyPilot API.

Private JSON supplies kubeconfigs and AWS resource identities. No credentials are
written. This proves direct SkyPilot provisioning, not ADP task admission. Uses
existing infrastructure; creates only a Spot node and temporary test Pods.
"""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

import boto3
from botocore.exceptions import WaiterError

PROXY = """import json,os,sys,urllib.request,urllib.error
x=json.load(sys.stdin)
r=urllib.request.Request("http://127.0.0.1:46581"+x["path"],method=x["method"],headers={"Authorization":"Bearer "+os.environ["SKYPILOT_SERVICE_TOKEN"],"Content-Type":"application/json"},data=json.dumps(x["body"]).encode() if x.get("body") is not None else None)
try:
 with urllib.request.urlopen(r,timeout=50) as z:
  raw=z.read(1048577)
  if len(raw)>1048576: raise ValueError("oversized response")
  print(json.dumps({"status":z.status,"request_id":z.headers.get("X-Skypilot-Request-ID"),"body":json.loads(raw)}))
except urllib.error.HTTPError as e:
 print(json.dumps({"status":e.code,"error":e.read(4096).decode()}))
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--evidence", required=True)
    parser.add_argument(
        "--launch", action="store_true", help="Perform real bounded Spot launch"
    )
    args = parser.parse_args()
    c = json.loads(Path(args.config).read_text())
    out = Path(args.evidence)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(out, 0o700)
    cap = c["capacity_id"]
    assert re.fullmatch(r"sp-[a-f0-9]{32}", cap)
    assert c["instance_type"] == "g4dn.xlarge"
    assert 1 <= c["max_minutes"] <= 60 and 0 < c["max_usd"] <= 10
    assert c["disk_gb"] <= 100
    assert c["provider_role_arn"].split(":")[4] == c["account_id"]
    env = {
        "SKYPILOT_USER_ID": hashlib.sha256(cap.encode()).hexdigest()[:8],
        "SKYPILOT_USER": "superplane-canary",
    }
    deadline = time.time() + c["max_minutes"] * 60

    def record(name, data):
        p = out / (name + ".json")
        p.write_text(json.dumps(data, indent=2, default=str) + "\n")
        os.chmod(p, 0o600)

    record("configuration", c)

    def kubectl(target, *parts, data=None, timeout=60):
        cmd = ["kubectl", "--kubeconfig", c[target + "_kubeconfig"], *parts]
        r = subprocess.run(
            cmd, input=data, text=True, capture_output=True, timeout=timeout
        )
        if r.returncode:
            raise RuntimeError(r.stderr[-2000:])
        return r.stdout

    def delete_owned(path, uid):
        # Pass the UID to the API server atomically; a replacement must survive.
        options = {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "preconditions": {"uid": uid},
            "propagationPolicy": "Background",
        }
        command = [
            "kubectl",
            "--kubeconfig",
            c["target_kubeconfig"],
            "delete",
            "--raw",
            path,
            "-f",
            "-",
        ]
        result = subprocess.run(
            command,
            input=json.dumps(options),
            text=True,
            capture_output=True,
            timeout=60,
        )
        if result.returncode and "NotFound" not in result.stderr:
            raise RuntimeError(result.stderr[-2000:])

    def api(method, path, body=None):
        r = json.loads(
            kubectl(
                "management",
                "-n",
                "skypilot",
                "exec",
                "-i",
                "deployment/skypilot-api",
                "-c",
                "authenticated-transport",
                "--",
                "python",
                "-c",
                PROXY,
                data=json.dumps({"method": method, "path": path, "body": body}),
            )
        )
        if r["status"] != 200:
            raise RuntimeError("SkyPilot response: " + json.dumps(r))
        return r

    def submit(path, body):
        r = api("POST", path, body)
        if not re.fullmatch(
            r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", r.get("request_id") or ""
        ):
            raise RuntimeError(
                "SkyPilot request ID unavailable; do not resubmit launch"
            )
        return r["request_id"]

    def status(request_id):
        r = api("GET", "/api/status?request_ids=" + request_id + "&all_status=true")[
            "body"
        ]
        assert isinstance(r, list) and len(r) == 1 and r[0]["request_id"] == request_id
        return {k: r[0].get(k) for k in ("request_id", "status", "error")}

    def operator_session():
        cred = boto3.client("sts").assume_role(
            RoleArn=c["operator_role_arn"], RoleSessionName="superplane-spot-canary"
        )["Credentials"]
        session = boto3.Session(
            aws_access_key_id=cred["AccessKeyId"],
            aws_secret_access_key=cred["SecretAccessKey"],
            aws_session_token=cred["SessionToken"],
            region_name=c["region"],
        )
        assert session.client("sts").get_caller_identity()["Account"] == c["account_id"]
        return session

    session = operator_session()
    ec2 = session.client("ec2")
    cluster = session.client("eks").describe_cluster(name=c["cluster_name"])["cluster"]
    assert cluster["arn"].split(":")[4] == c["account_id"]
    assert cluster["resourcesVpcConfig"]["vpcId"] == c["vpc_id"]
    identity = api("GET", "/internal/provider-identity")["body"]
    record("provider-identity", identity)
    assert (
        identity.get("configured") is True
        and identity.get("role_arn") == c["provider_role_arn"]
    ), identity
    # Run the real backend cloud check under the existing operator context.
    # The service proxy intentionally does not expose installation operations.
    # Use a lightweight HTTP client instead of importing a second SkyPilot CLI.
    check_code = "import json,urllib.request; r=urllib.request.Request('http://127.0.0.1:46580/check',data=json.dumps({'clouds':['aws'],'verbose':True}).encode(),headers={'Content-Type':'application/json'}); z=urllib.request.urlopen(r,timeout=40); print(json.dumps({'request_id':z.headers.get('X-Skypilot-Request-ID'),'status':z.status}))"
    check = json.loads(
        kubectl(
            "management",
            "-n",
            "skypilot",
            "exec",
            "deployment/skypilot-api",
            "-c",
            "skypilot-api",
            "--",
            "python",
            "-c",
            check_code,
        )
    )
    check_id = check["request_id"]
    assert re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", check_id)
    record("provider-check-handle", check)
    check_until = time.time() + 300
    while time.time() < check_until:
        checked = status(check_id)
        if checked["status"] not in ("PENDING", "WAITING", "RUNNING"):
            break
        time.sleep(5)
    record("provider-check-status", checked)
    assert checked["status"] == "SUCCEEDED", "Actual provider check did not complete"
    log_code = "import pathlib,sys;print(pathlib.Path('/home/sky/.sky/api_server/request_logs/'+sys.stdin.read().strip()+'.log').read_text())"
    check_log = kubectl(
        "management",
        "-n",
        "skypilot",
        "exec",
        "-i",
        "deployment/skypilot-api",
        "-c",
        "skypilot-api",
        "--",
        "python",
        "-c",
        log_code,
        data=check_id,
    )
    record("provider-check-log", {"output": check_log})
    plain_log = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", check_log)
    assert re.search(
        r"^\s*AWS: enabled \[[^\]]*\bcompute\b", plain_log, re.MULTILINE
    ), "AWS compute was not enabled by the real provider check"
    price = ec2.describe_spot_price_history(
        InstanceTypes=[c["instance_type"]],
        ProductDescriptions=["Linux/UNIX"],
        StartTime=__import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ),
    )["SpotPriceHistory"]
    assert (
        price
        and max(float(p["SpotPrice"]) for p in price) * c["max_minutes"] / 60 + 1
        < c["max_usd"]
    )
    record("spot-price", price)
    discovery = {
        "apiVersion": "node.eks.aws/v1alpha1",
        "kind": "NodeConfig",
        "spec": {
            "cluster": {
                "name": c["cluster_name"],
                "apiServerEndpoint": cluster["endpoint"],
                "certificateAuthority": cluster["certificateAuthority"]["data"],
                "cidr": cluster["kubernetesNetworkConfig"]["serviceIpv4Cidr"],
            },
            "kubelet": {
                "flags": [
                    "--node-labels=superplane.ai/capacity=" + cap,
                    "--register-with-taints=superplane.ai/capacity="
                    + cap
                    + ":NoSchedule",
                ]
            },
        },
    }
    labels = {
        "superplane-capacity": cap,
        "superplane-spot-only": "true",
        "superplane-max-gpus-per-node": "1",
        "superplane-approved-regions": json.dumps(
            [[c["region"], c["image_id"]]], separators=(",", ":")
        ),
        "superplane-binding-version": "1",
        "superplane-account": c["account_id"],
        "superplane-region": c["region"],
        "superplane-image": c["image_id"],
        "superplane-vpc": c["vpc_id"],
        "superplane-subnets": ",".join(c["subnet_ids"]),
        "superplane-security-group": c["security_group_id"],
        "superplane-profile": c["instance_profile"],
        "superplane-disk-gb": str(c["disk_gb"]),
        "superplane-node-count": "1",
    }
    task = {
        "name": cap,
        "num_nodes": 1,
        "resources": {
            "cloud": "aws",
            "region": c["region"],
            "zone": c["zone"],
            "instance_type": c["instance_type"],
            "image_id": c["image_id"],
            "use_spot": True,
            "disk_size": c["disk_gb"],
            "labels": labels,
        },
        "setup": "set -eu\nprintf '%s' '"
        + base64.b64encode(json.dumps(discovery).encode()).decode()
        + "' | base64 -d | sudo tee /etc/eks/superplane-node.json >/dev/null\nsudo nodeadm init --config-source file:///etc/eks/superplane-node.json",
        "run": "remaining=$(( "
        + str(int(deadline))
        + ' - $(date +%s) )); if [ "$remaining" -gt 0 ]; then sleep "$remaining"; fi',
    }
    body = {
        "task": json.dumps(task),
        "cluster_name": cap,
        "retry_until_up": False,
        "down": True,
        "idle_minutes_to_autostop": 0,
        "env_vars": env,
        "override_skypilot_config": {
            "aws": {
                "remote_identity": c["instance_profile"],
                "vpc_name": c["vpc_name"],
                "security_group_name": c["security_group_name"],
                "disk_encrypted": True,
                "ssh_user": "ec2-user",
            }
        },
    }
    # Pinned upstream drops AWS task-scoped overrides in Resources.copy.
    # Use its supported request-scoped binding. SkyPilot cloud-init creates
    # its own SSH user on the selected vendor image.
    body["override_skypilot_config"]["aws"].pop("ssh_user")
    record("launch-request", body)
    if not args.launch:
        print("Validated live prerequisites; launch not requested", flush=True)
        return
    if (out / "launch-attempt.json").exists():
        raise RuntimeError(
            "Launch already attempted; inspect original before any replacement"
        )
    filters = [{"Name": "tag:superplane-capacity", "Values": [cap]}]

    def instances():
        return [
            i
            for page in ec2.get_paginator("describe_instances").paginate(
                Filters=filters
            )
            for r in page["Reservations"]
            for i in r["Instances"]
        ]

    assert not instances(), "Canary capacity already exists"
    nodes = []
    created = []
    record(
        "launch-attempt",
        {"started_at": time.time(), "capacity": cap, "deadline": deadline},
    )
    launch_id = None
    try:
        launch_id = submit("/launch", body)
        record("launch-handle", {"request_id": launch_id})
        print("SkyPilot launch accepted: " + launch_id, flush=True)
        while time.time() < deadline - 240:
            current = status(launch_id)
            record("launch-status", current)
            inv = instances()
            record("instances", inv)
            assert len(inv) <= 1, "Unexpected extra instances"
            for i in inv:
                assert (
                    i["ImageId"] == c["image_id"]
                    and i["InstanceType"] == c["instance_type"]
                    and i["InstanceLifecycle"] == "spot"
                )
                assert (
                    i["SubnetId"] in c["subnet_ids"]
                    and i["SecurityGroups"][0]["GroupId"] == c["security_group_id"]
                )
            all_nodes = json.loads(
                kubectl(
                    "target",
                    "get",
                    "nodes",
                    "-l",
                    "superplane.ai/capacity=" + cap,
                    "-o",
                    "json",
                )
            )["items"]
            if all_nodes:
                assert len(all_nodes) == 1 and inv
                node = all_nodes[0]
                assert node["spec"]["providerID"].endswith("/" + inv[0]["InstanceId"])
                nodes = all_nodes
                record("node", node)
                if current["status"] == "SUCCEEDED" and any(
                    x["type"] == "Ready" and x["status"] == "True"
                    for x in node["status"]["conditions"]
                ):
                    break
            if current["status"] in ("FAILED", "CANCELLED"):
                raise RuntimeError("SkyPilot launch failed: " + json.dumps(current))
            print(
                "Launch "
                + current["status"]
                + ", EC2 "
                + ",".join(i["State"]["Name"] for i in inv),
                flush=True,
            )
            time.sleep(15)
        else:
            raise RuntimeError("Node did not join before bounded deadline")
        node_name = nodes[0]["metadata"]["name"]
        short = cap[:15]
        tolerations = [
            {
                "key": "superplane.ai/capacity",
                "operator": "Equal",
                "value": cap,
                "effect": "NoSchedule",
            }
        ]

        def pod(name, spec):
            doc = {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {
                    "name": name,
                    "namespace": c["namespace"],
                    "labels": {"superplane.ai/capacity": cap},
                },
                "spec": {
                    "nodeName": node_name,
                    "dnsPolicy": "Default",
                    "automountServiceAccountToken": False,
                    "tolerations": tolerations,
                    **spec,
                },
            }
            response = json.loads(
                kubectl(
                    "target", "create", "-f", "-", "-o", "json", data=json.dumps(doc)
                )
            )
            created.append({"name": name, "uid": response["metadata"]["uid"]})
            record("created-pods", created)

        plugin = json.loads(
            kubectl(
                "target",
                "-n",
                "kube-system",
                "get",
                "daemonset",
                c["device_plugin_name"],
                "-o",
                "json",
            )
        )
        assert plugin["metadata"]["uid"] == c["device_plugin_uid"]
        record("device-plugin", plugin)
        while time.time() < deadline - 180:
            n = json.loads(kubectl("target", "get", "node", node_name, "-o", "json"))
            record("node-gpu", n)
            plugins = json.loads(
                kubectl(
                    "target",
                    "-n",
                    "kube-system",
                    "get",
                    "pods",
                    "--field-selector",
                    "spec.nodeName=" + node_name,
                    "-o",
                    "json",
                )
            )["items"]
            matching = [
                p
                for p in plugins
                if any(
                    o.get("uid") == c["device_plugin_uid"] and o.get("controller")
                    for o in p["metadata"].get("ownerReferences", [])
                )
            ]
            record("device-plugin-pods", matching)
            if (
                n["status"].get("allocatable", {}).get("nvidia.com/gpu") == "1"
                and len(matching) == 1
                and any(
                    x["type"] == "Ready" and x["status"] == "True"
                    for x in matching[0]["status"].get("conditions", [])
                )
            ):
                break
            time.sleep(10)
        else:
            raise RuntimeError("GPU device plugin did not advertise one GPU")
        workload = short + "-cuda"
        pod(
            workload,
            {
                "restartPolicy": "Never",
                "activeDeadlineSeconds": 180,
                "containers": [
                    {
                        "name": "cuda",
                        "command": ["/cuda-samples/sample"],
                        "image": "nvcr.io/nvidia/k8s/cuda-sample@sha256:9855f4c8500addf185360474184b9efdaf4384284779aa9173dcd70164a4ae6f",
                        "resources": {"limits": {"nvidia.com/gpu": 1}},
                    }
                ],
            },
        )
        while time.time() < deadline - 60:
            p = json.loads(
                kubectl(
                    "target", "-n", c["namespace"], "get", "pod", workload, "-o", "json"
                )
            )
            record("workload", p)
            if p["status"]["phase"] in ("Succeeded", "Failed"):
                logs = kubectl("target", "-n", c["namespace"], "logs", workload)
                record("workload-logs", {"output": logs})
                assert p["status"]["phase"] == "Succeeded" and "Test PASSED" in logs
                print("GPU CUDA vector-add workload PASSED on " + node_name, flush=True)
                record(
                    "success",
                    {
                        "capacity": cap,
                        "instance_id": inv[0]["InstanceId"],
                        "node": node_name,
                        "workload_uid": p["metadata"]["uid"],
                    },
                )
                break
            time.sleep(10)
        else:
            raise RuntimeError("CUDA workload did not finish before deadline")
    finally:
        errors = []
        if launch_id:
            try:
                current = status(launch_id)
                if current["status"] in ("PENDING", "WAITING", "RUNNING"):
                    # Operator cleanup of this exact original request. Public
                    # service proxy intentionally does not expose cancellation.
                    cancel_code = "import json,sys,urllib.request; x=json.load(sys.stdin); r=urllib.request.Request('http://127.0.0.1:46580/api/cancel',data=json.dumps(x).encode(),headers={'Content-Type':'application/json'}); z=urllib.request.urlopen(r,timeout=30); print(json.dumps({'status':z.status,'request_id':z.headers.get('X-Skypilot-Request-ID')}))"
                    cancelled = json.loads(
                        kubectl(
                            "management",
                            "-n",
                            "skypilot",
                            "exec",
                            "-i",
                            "deployment/skypilot-api",
                            "-c",
                            "skypilot-api",
                            "--",
                            "python",
                            "-c",
                            cancel_code,
                            data=json.dumps(
                                {"request_ids": [launch_id], "env_vars": env}
                            ),
                        )
                    )
                    record("launch-cancellation", cancelled)
                    until = time.time() + 180
                    while time.time() < until:
                        current = status(launch_id)
                        if current["status"] not in ("PENDING", "WAITING", "RUNNING"):
                            break
                        time.sleep(5)
                record("launch-terminal", current)
                if current["status"] in ("PENDING", "WAITING", "RUNNING"):
                    errors.append(
                        "Original launch is not terminal; late allocation remains possible"
                    )
            except Exception as e:
                errors.append("Launch reconciliation: " + str(e))
        else:
            errors.append(
                "Launch response uncertain; original request handle unavailable"
            )
        for p in reversed(created):
            try:
                delete_owned(
                    "/api/v1/namespaces/" + c["namespace"] + "/pods/" + p["name"],
                    p["uid"],
                )
            except Exception as e:
                errors.append(str(e))
        try:
            down_id = submit(
                "/down", {"cluster_name": cap, "purge": False, "env_vars": env}
            )
            record("down-handle", {"request_id": down_id})
            end = time.time() + 240
            while time.time() < end:
                down = status(down_id)
                record("down-status", down)
                if down["status"] not in ("PENDING", "WAITING", "RUNNING"):
                    break
                time.sleep(10)
            if down["status"] != "SUCCEEDED":
                errors.append("SkyPilot teardown did not succeed: " + down["status"])
        except Exception as e:
            errors.append(str(e))
        # Cleanup may outlive the initial one-hour STS session.
        ec2 = operator_session().client("ec2")
        inv = instances()
        active = [
            i for i in inv if i["State"]["Name"] not in ("terminated", "shutting-down")
        ]
        if active:
            ids = [i["InstanceId"] for i in active]
            ec2.terminate_instances(InstanceIds=ids)
            record("fallback-termination", {"instance_ids": ids})
        ids = [i["InstanceId"] for i in inv]
        if ids:
            try:
                ec2.get_waiter("instance_terminated").wait(
                    InstanceIds=ids, WaiterConfig={"Delay": 10, "MaxAttempts": 30}
                )
            except WaiterError:
                # Disposable canary nodes have no retained user workload/data.
                # A guest shutdown must not hold paid capacity indefinitely.
                observed = instances()
                assert {i["InstanceId"] for i in observed} == set(ids)
                remaining = [
                    i["InstanceId"]
                    for i in observed
                    if i["State"]["Name"] == "shutting-down"
                ]
                if remaining:
                    ec2.terminate_instances(
                        InstanceIds=remaining, Force=True, SkipOsShutdown=True
                    )
                    record("forced-termination", {"instance_ids": remaining})
                    try:
                        ec2.get_waiter("instance_terminated").wait(
                            InstanceIds=ids,
                            WaiterConfig={"Delay": 10, "MaxAttempts": 18},
                        )
                    except WaiterError:
                        record("termination-waiter-expired", {"instance_ids": ids})
        final_instances = instances()
        terminated = all(i["State"]["Name"] == "terminated" for i in final_instances)
        if not terminated:
            errors.append("AWS has not completed instance termination")
        for n in nodes if terminated else []:
            try:
                delete_owned(
                    "/api/v1/nodes/" + n["metadata"]["name"], n["metadata"]["uid"]
                )
            except Exception as e:
                errors.append(str(e))
        volumes = ec2.describe_volumes(Filters=filters)["Volumes"]
        interfaces = ec2.describe_network_interfaces(Filters=filters)[
            "NetworkInterfaces"
        ]
        record(
            "cleanup",
            {
                "instances": [
                    {"id": i["InstanceId"], "state": i["State"]["Name"]}
                    for i in final_instances
                ],
                "volumes": volumes,
                "interfaces": interfaces,
                "errors": errors,
            },
        )
        if volumes or interfaces or errors:
            raise RuntimeError(
                "Cleanup incomplete; inspect tagged resources and errors in evidence"
            )
        print(
            "Verified no live tagged EC2, volumes or interfaces remain",
            flush=True,
        )


if __name__ == "__main__":
    main()
