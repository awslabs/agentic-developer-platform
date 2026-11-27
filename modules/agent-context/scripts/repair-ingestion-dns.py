"""Apply only the source-owned ingestion DNS rule, retaining the activation ledger.

The private plan pins the original policy and running workload specifications.
The workflow owns the Context deployment lane. No image, schema, configuration,
IAM or accounting mutation is performed by this repair.
"""

import argparse
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess

SCRIPTS = Path(__file__).parent
ROOT = SCRIPTS.parents[2]
NAMESPACE = "agent-context"
POLICY = "ingestion-worker-isolation"


def read(command):
    return subprocess.check_output(command, text=True, cwd=ROOT, timeout=60)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def desired_policy(live, cluster):
    import yaml

    cidr = runpy.run_path(str(SCRIPTS / "ingestion-cluster-dns.py"))["resolver_cidr"](
        cluster, cluster["name"]
    )
    template = (SCRIPTS.parent / "manifests/ingestion-networkpolicy.yaml").read_text()
    desired = yaml.safe_load(template.replace("${NAMESPACE}", NAMESPACE).replace("${INGESTION_CLUSTER_DNS_CIDR}", cidr))
    before = deepcopy(live["spec"])
    before.setdefault("ingress", [])
    if live["metadata"]["name"] != POLICY or live["metadata"]["namespace"] != NAMESPACE:
        raise ValueError("Wrong ingestion policy")
    peer = {"ipBlock": {"cidr": cidr}}
    expected = deepcopy(before)
    if peer in expected["egress"][0]["to"]:
        raise ValueError("DNS rule already installed; reconcile the original repair")
    expected["egress"][0]["to"].append(peer)
    if expected != desired["spec"]:
        raise ValueError("Repair would change more than the exact DNS peer")
    return desired


def inventory():
    objects = json.loads(read(["kubectl", "get", "deployment,scaledjob,cronjob", "-n", NAMESPACE, "-o", "json"]))
    return {item["kind"] + "/" + item["metadata"]["name"]: digest(item["spec"]) for item in objects["items"]}


def observe(environment):
    cluster = json.loads(read(["aws", "eks", "describe-cluster", "--name", f"adp-{environment}-eks-cluster", "--output", "json"]))["cluster"]
    live = json.loads(read(["kubectl", "get", "networkpolicy", POLICY, "-n", NAMESPACE, "-o", "json"]))
    return cluster, live, inventory()


def validate_plan(plan, source, account, cluster, live, workloads):
    if set(plan) != {"schema_version", "baseline_revision", "build_revision", "account", "environment", "cluster_arn", "policy_uid", "policy_resource_version", "before_spec", "after_spec", "workloads"}:
        raise ValueError("Unexpected DNS repair plan fields")
    if (plan["schema_version"] != "context-dns-repair/v1" or plan["build_revision"] != source
            or plan["account"] != account or plan["environment"] != "dev"
            or plan["cluster_arn"] != cluster["arn"]
            or plan["policy_uid"] != live["metadata"]["uid"]
            or plan["policy_resource_version"] != live["metadata"]["resourceVersion"]
            or plan["before_spec"] != live["spec"] or plan["workloads"] != workloads
            or plan["after_spec"] != desired_policy(live, cluster)["spec"]):
        raise ValueError("DNS repair plan no longer matches the source or installed target")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--proof", type=Path)
    args = parser.parse_args()
    source = read(["git", "rev-parse", "HEAD"]).strip()
    identity = json.loads(read(["aws", "sts", "get-caller-identity"]))
    account = identity["Account"]
    if account != "879318057152":
        raise ValueError("Wrong deployment account")
    environment = "dev"
    bucket = f"adp-{environment}-deployment-evidence-{account}"
    ledger_uri = f"s3://{bucket}/product-context/activation/epic-8149.json"
    release = runpy.run_path(str(SCRIPTS / "product-context-release.py"))
    ledger, _ = release["read_ledger"](bucket, "product-context/activation/epic-8149.json")
    cluster, live, workloads = observe(environment)
    if args.prepare:
        plan = {"schema_version": "context-dns-repair/v1", "baseline_revision": ledger["baseline_revision"],
                "build_revision": source, "account": account, "environment": environment,
                "cluster_arn": cluster["arn"], "policy_uid": live["metadata"]["uid"],
                "policy_resource_version": live["metadata"]["resourceVersion"],
                "before_spec": live["spec"], "after_spec": desired_policy(live, cluster)["spec"], "workloads": workloads}
        with args.prepare.open("x") as output:
            output.write(json.dumps(plan, indent=2) + "\n")
        return
    if not args.proof or not re.fullmatch(r"[a-f0-9]{64}", args.sha256 or ""):
        parser.error("Apply requires a private plan digest and proof path")
    if os.environ.get("GITHUB_RUN_ATTEMPT") != "1" or os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("Use one fresh main workflow attempt")
    run_id = os.environ["GITHUB_RUN_ID"] + "/1"
    if not identity["Arn"].startswith(f"arn:aws:sts::{account}:assumed-role/adp-dev-context-trusted-deployment/"):
        raise ValueError("Repair requires Context deployment authority")
    if os.environ.get("ADP_CONTEXT_ACTIVATION_LEDGER_URI") != ledger_uri:
        raise ValueError("Protected activation ledger differs")
    import boto3

    key = f"product-context/release/dns-repairs/{args.sha256}.json"
    response = boto3.client("s3").get_object(Bucket=bucket, Key=key)
    raw = response["Body"].read(1024 * 1024 + 1)
    if (len(raw) > 1024 * 1024 or hashlib.sha256(raw).hexdigest() != args.sha256
            or not response.get("VersionId") or response.get("ServerSideEncryption") not in ("AES256", "aws:kms")):
        raise ValueError("Private plan bytes or protection differ")
    plan = json.loads(raw)
    validate_plan(plan, source, account, cluster, live, workloads)
    proof = {"plan_sha256": args.sha256, "run_id": run_id, "principal": identity["Arn"],
             "plan_version": response["VersionId"], "plan_read_request_id": response["ResponseMetadata"]["RequestId"],
             "status": "validated", "policy_uid": live["metadata"]["uid"]}

    def save():
        args.proof.write_text(json.dumps(proof, indent=2) + "\n")

    save()
    release["reserve_activation"](raw, args.sha256, ledger_uri, f"s3://{bucket}/{key}", NAMESPACE, run_id)
    proof["status"] = "reserved"
    save()
    # JSON Patch tests make a concurrent edit fail without changing the policy.
    patch = [{"op": "test", "path": "/metadata/uid", "value": plan["policy_uid"]},
             {"op": "test", "path": "/metadata/resourceVersion", "value": plan["policy_resource_version"]},
             {"op": "test", "path": "/spec", "value": plan["before_spec"]},
             {"op": "add", "path": "/spec/egress/0/to/-", "value": plan["after_spec"]["egress"][0]["to"][-1]}]
    read(["kubectl", "patch", "networkpolicy", POLICY, "-n", NAMESPACE, "--type=json", "-p", json.dumps(patch)])
    _, after, current_workloads = observe(environment)
    after_spec = deepcopy(after["spec"])
    after_spec.setdefault("ingress", [])
    if after_spec != plan["after_spec"] or current_workloads != workloads:
        raise ValueError("Installed DNS policy or retained workloads differ")
    proof.update(status="verified", policy_resource_version=after["metadata"]["resourceVersion"], workloads_unchanged=True)
    save()
    print(json.dumps(proof))


if __name__ == "__main__":
    main()
