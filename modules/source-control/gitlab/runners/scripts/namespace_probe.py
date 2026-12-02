"""Read actual namespace resources with the protected deployment identity."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from deployment_scope import FIELDS as DEPLOYMENT_FIELDS, validate as validate_deployment_scope

from deployment_guard import check_identity


def require(condition, code):
    if not condition:
        raise ValueError(code)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate(config, env):
    require(isinstance(config, dict) and set(config) - DEPLOYMENT_FIELDS == {
        "schema_version", "account_id", "region", "cluster_name", "role_arn", "run_id",
        "parent_group_id", "product_group_ids", "fixture_group_ids"} and config["schema_version"] == 1,
        "namespace_probe_config_invalid")
    validate_deployment_scope(config, env, config["account_id"], "dev", config["region"], config["role_arn"])
    require(config["account_id"] == env["ACCOUNT_ID"] and re.fullmatch(r"[0-9]{12}", config["account_id"])
            and config["region"] == env["AWS_REGION"] and re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]+", config["region"])
            and config["cluster_name"] == "adp-dev-eks-cluster"
            and config["role_arn"] == env["EXPECTED_ROLE"]
            and config["role_arn"] == f"arn:aws:iam::{config['account_id']}:role/adp-dev-gitlab-trusted-deployment",
            "namespace_probe_target_mismatch")
    require(config["run_id"] == env["QUALIFICATION_RUN_ID"]
            and re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", config["run_id"]),
            "namespace_probe_run_mismatch")
    product, fixtures = config["product_group_ids"], config["fixture_group_ids"]
    require(isinstance(product, list) and 1 <= len(product) <= 4
            and isinstance(fixtures, list) and len(fixtures) == 2
            and all(isinstance(g, str) and re.fullmatch(r"[1-9][0-9]*", g)
                    for g in product + fixtures + [config["parent_group_id"]])
            and len(set(product + fixtures)) == len(product + fixtures)
            and config["parent_group_id"] not in product + fixtures,
            "namespace_probe_groups_invalid")
    require(digest(config) == env["PROBE_CONFIG_SHA256"], "namespace_probe_config_digest_mismatch")
    require(re.fullmatch(r"[0-9a-f]{40}", env["SOURCE_REVISION"]), "namespace_probe_source_invalid")
    return config


def command(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)


def verify(config, directory, *, run=command):
    def read(args):
        result = run(args)
        require(result.returncode == 0, "namespace_probe_read_failed")
        return json.loads(result.stdout)

    identity = read(["aws", "sts", "get-caller-identity", "--output", "json"])
    check_identity(identity, config["role_arn"])
    associations = read(["aws", "eks", "list-associated-access-policies", "--cluster-name", config["cluster_name"],
                         "--principal-arn", config["role_arn"], "--region", config["region"], "--output", "json"])
    groups = config["product_group_ids"] + config["fixture_group_ids"]
    namespaces = sorted(f"gitlab-runner-{g}" for g in groups)
    policies = associations["associatedAccessPolicies"]
    require(len(policies) == 1 and policies[0]["policyArn"] == "arn:aws:eks::aws:cluster-access-policy/AmazonEKSAdminPolicy"
            and policies[0]["accessScope"]["type"] == "namespace"
            and sorted(policies[0]["accessScope"]["namespaces"]) == namespaces,
            "namespace_probe_scope_mismatch")
    kubeconfig = str(directory / "kubeconfig")
    result = run(["aws", "eks", "update-kubeconfig", "--name", config["cluster_name"], "--region", config["region"],
                  "--kubeconfig", kubeconfig])
    require(result.returncode == 0, "namespace_probe_kubeconfig_failed")
    observed = []
    for group in groups:
        namespace = f"gitlab-runner-{group}"
        prefix = ["kubectl", "--kubeconfig", kubeconfig, "--request-timeout=20s"]
        account = read(prefix + ["get", "serviceaccount", "gitlab-runner", "-n", namespace, "-o", "json"])
        require(account["metadata"]["namespace"] == namespace and account["metadata"]["name"] == "gitlab-runner"
                and account["metadata"]["annotations"].get("eks.amazonaws.com/role-arn")
                == f"arn:aws:iam::{config['account_id']}:role/adp-dev-gitlab-runner-{group}",
                "namespace_probe_service_account_mismatch")
        pods = read(prefix + ["get", "pods", "-n", namespace, "-o", "json"])
        require(isinstance(pods.get("items"), list)
                and all(pod["metadata"]["namespace"] == namespace for pod in pods["items"]),
                "namespace_probe_pod_scope_mismatch")
        observed.append({"namespace": namespace, "service_account_read": True, "pods_listed": True,
                         "pod_count": len(pods["items"])})
    outside = run(["kubectl", "--kubeconfig", kubeconfig, "--request-timeout=20s", "get", "pods", "-n", "kube-system", "-o", "json"])
    # A timeout, missing route, 401 or malformed kubeconfig is not an authorization
    # denial. Require Kubernetes' explicit forbidden response for this resource.
    require(outside.returncode != 0 and "Error from server (Forbidden)" in outside.stderr
            and 'cannot list resource "pods"' in outside.stderr,
            "namespace_probe_outside_denial_unverified")
    return {"configuration_sha256": digest(config), "principal_sha256": digest(identity["Arn"]),
            "expected_role_sha256": digest(config["role_arn"]), "namespaces": observed,
            "outside_namespace": "kube-system", "outside_access_forbidden": True, "runtime_mutation": False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("validate", "verify"))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        config = validate(json.loads(os.environ["NAMESPACE_PROBE_CONFIG"]), os.environ)
        if args.phase == "validate":
            return 0
        with tempfile.TemporaryDirectory(prefix="gitlab-namespace-probe-", dir=os.environ["RUNNER_TEMP"]) as path:
            receipt = verify(config, Path(path))
        receipt.update(source_revision=os.environ["SOURCE_REVISION"], run_id=int(os.environ["GITHUB_RUN_ID"]),
                       run_attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]))
        # Only redacted observations enter logs. Account/role hashes survive
        # Actions masking and can be independently bound to the expected session.
        print("namespace_probe_verified " + json.dumps(receipt, sort_keys=True))
    except Exception as error:
        code = str(error) if type(error) is ValueError and re.fullmatch(r"namespace_probe_[a-z_]+", str(error)) else "namespace_probe_failed"
        print(code)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
