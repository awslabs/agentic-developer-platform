#!/usr/bin/env python3
"""Explicit, reviewed Auto Mode network-policy preparation in the platform backend."""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


door = module("network_door_installer", HERE / "deploy-worker-door.py")
guard = module("network_scoped_plan", ROOT / ".github/scripts/verify_scoped_plan.py")
upgrade = module("network_upgrade_state", ROOT / "platform/scripts/upgrade-state.py")
network = module("network_upgrade_audit", ROOT / "platform/scripts/upgrade-network.py")
common, require, private_json = door.common, door.require, door.private_json
INFRA = ROOT / "platform/infra"
TARGET = "module.eks.kubernetes_config_map.amazon_vpc_cni[0]"
ENABLED = {"enable-network-policy-controller": "true"}
# Terraform retains checks for pruned branches in a named target plan. These
# exact source checks are outside the controller's dependency graph, not passes
# for their modules. Refuse if any listed consumer enters this plan, or if a
# check fails, is new, or belongs to a selected dependency.
UNSELECTED_CHECKS = {
    **{f"module.bedrock_invocation_logging.var.{name}": ("module.bedrock_invocation_logging.",)
       for name in ("automation_permissions_boundary_arn", "retention_in_days")},
    **{f"module.ecr.var.{name}": ("module.ecr.",) for name in ("image_tag_mutability", "repository_encryption")},
    **{f"module.eks.aws_iam_role_policy.{name}": (f"module.eks.aws_iam_role_policy.{name}",)
       for name in ("gateway_sts", "tools_facade_authorize", "tools_facade_executions", "tools_facade_invoke",
                    "tools_reconciler", "tools_reconciler_native_cleanup")},
    "module.eks.var.automation_permissions_boundary_arn": ("module.eks.aws_iam_role.",),
    "module.eks.var.gateway_customer_role_arns": ("module.eks.aws_iam_role_policy.gateway_sts",),
    "var.gateway_customer_role_arns": ("module.eks.aws_iam_role_policy.gateway_sts",),
    "module.eks.var.tools_agentcore_gateway_arn": ("module.eks.aws_iam_role_policy.tools_facade_invoke",),
    "module.eks.var.tools_execution_table_arn": ("module.eks.aws_iam_role_policy.tools_facade_executions", "module.eks.aws_iam_role_policy.tools_reconciler"),
    "module.eks.var.tools_internal_authorize_api_arn": ("module.eks.aws_iam_role_policy.tools_facade_authorize", "module.eks.aws_iam_role_policy.tools_reconciler_native_cleanup"),
    "terraform_data.worker_access_retirement": ("terraform_data.worker_access_retirement",),
    **{f"var.{name}": ("kubernetes_role_v1.shared_tools_release", "kubernetes_role_binding_v1.shared_tools_release",
                       "kubernetes_role_v1.tools_browser_observer", "kubernetes_role_binding_v1.tools_browser_observer")
       for name in ("shared_tools_browser_namespace", "shared_tools_browser_resource_name")},
    "var.tools_handoff_adapter_namespace": ("kubernetes_role_v1.tools_handoff", "kubernetes_role_binding_v1.tools_handoff", "kubernetes_config_map_v1.tools_adapter_runtime"),
}


def sha(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def resources(state):
    result = {}
    for row in state.get("resources", []):
        if row.get("mode", "managed") != "managed":
            continue
        prefix = row.get("module", "")
        for item in row.get("instances", []):
            require(not item.get("deposed"), "Resolve deposed platform resources before network preparation")
            address = (prefix + "." if prefix else "") + row["type"] + "." + row["name"]
            if "index_key" in item:
                address += "[" + json.dumps(item["index_key"]) + "]"
            require(address not in result, "Ambiguous original platform state")
            result[address] = item["attributes"]
    return result


def owned_controller(state, live):
    before = resources(state).get(TARGET)
    require((before is None and live is None) or (before is not None and live is not None
            and before["metadata"][0]["uid"] == live["metadata"]["uid"]
            and before["metadata"][0]["name"] == live["metadata"]["name"] == "amazon-vpc-cni"
            and before["metadata"][0]["namespace"] == live["metadata"]["namespace"] == "kube-system"
            and before["data"] == live.get("data") == ENABLED),
            "Network controller is unowned, missing or differs from original platform state")


def select(selector, labels):
    require(set(selector) <= {"matchLabels", "matchExpressions"}, "Unknown NetworkPolicy selector")
    if any(labels.get(k) != v for k, v in selector.get("matchLabels", {}).items()):
        return False
    for row in selector.get("matchExpressions", []):
        key, op, values = row["key"], row["operator"], row.get("values", [])
        require(op in {"In", "NotIn", "Exists", "DoesNotExist"}, "Unknown NetworkPolicy expression")
        if ((op == "In" and labels.get(key) not in values)
                or (op == "NotIn" and labels.get(key) in values)
                or (op == "Exists" and key not in labels)
                or (op == "DoesNotExist" and key in labels)):
            return False
    return True


def inventory(policies, pods, namespaces, nodeclasses):
    """Review semantics and identities, excluding timestamps/resourceVersion churn."""
    def meta(row):
        m = row["metadata"]
        return {key: m[key] for key in ("name", "namespace", "uid", "labels") if key in m}

    rows = [{"metadata": meta(p), "spec": p["spec"]} for p in policies["items"]]
    selected = []
    for pod in pods["items"]:
        if pod.get("status", {}).get("phase") in {"Succeeded", "Failed"}:
            continue
        m, spec = pod["metadata"], pod["spec"]
        matches = [p for p in rows if p["metadata"]["namespace"] == m["namespace"]
                   and select(p["spec"]["podSelector"], m.get("labels", {}))]
        if not matches:
            continue
        selected.append({"metadata": meta(pod), "owners": m.get("ownerReferences", []),
            "host_network": spec.get("hostNetwork", False), "service_account": spec.get("serviceAccountName"),
            "pod_spec_sha256": sha(spec),
            "phase": pod.get("status", {}).get("phase"), "pod_ip": pod.get("status", {}).get("podIP"),
            "host_ip": pod.get("status", {}).get("hostIP"),
            "containers": [{key: c[key] for key in ("name", "image", "command", "args") if key in c}
                           for c in spec["containers"]],
            "policies": sorted(p["metadata"]["name"] for p in matches),
            "egress_isolated_without_allow": any("Egress" in p["spec"].get("policyTypes", []) for p in matches)
                and not any(p["spec"].get("egress") for p in matches)})
    # An operator must inspect deliberate isolation (for example a sleep-only
    # image-prepull DaemonSet). Never add a permissive policy to pass this review.
    if any(p["metadata"]["namespace"] == "adp-agents" and p["metadata"]["name"] == "default-deny-egress" for p in rows):
        require(any(p["metadata"]["namespace"] == "adp-agents" and network.collector_allowed(p) for p in rows),
                "Install the canonical ADOT collector DNS/HTTPS egress policy before network preparation")
    def order(r):
        return (r["metadata"].get("namespace", ""), r["metadata"]["name"])

    return {"policies": sorted(rows, key=order), "selected_pods": sorted(selected, key=order),
            "namespaces": sorted([meta(n) for n in namespaces["items"]], key=lambda r: r["name"]),
            "nodeclasses": sorted([{"metadata": meta(n), "spec": n["spec"]} for n in nodeclasses["items"]], key=order)}


def unselected_checks(document):
    addresses = [row["address"] for row in document.get("resource_changes", [])]
    result = []
    for check in document.get("checks", []):
        if check.get("status") == "pass":
            continue
        name = check.get("address", {}).get("to_display")
        excluded = UNSELECTED_CHECKS.get(name)
        require(check.get("status") == "unknown" and excluded
                and all(row.get("status") in {"pass", "unknown"} for row in check.get("instances", []))
                and not any(address.startswith(prefix) for address in addresses for prefix in excluded),
                "Network plan has an unresolved selected, failed or unrecognized check")
        result.append(name)
    return sorted(result)


def plan_contract(document, *, rollback=False):
    require(document.get("errored") is False and not document.get("deferred_changes"), "Network plan errored or deferred")
    rows = document.get("resource_changes")
    require(isinstance(rows, list) and len({r["address"] for r in rows}) == len(rows), "Network plan resources missing or ambiguous")
    require(not any(row.get("previous_address") or row.get("importing") or row.get("change", {}).get("importing") for row in rows),
            "Network preparation does not move or import original platform resources")
    unselected_checks(document)
    require(not document.get("resource_drift"), "Reconcile platform drift before network preparation")
    for name, change in document.get("output_changes", {}).items():
        if change.get("actions") == ["no-op"]:
            continue
        require(name == "release_configuration" and change.get("actions") == ["update"]
                and isinstance(change.get("before"), dict) and isinstance(change.get("after"), dict)
                and not common.contains_unknown(change.get("after_unknown")),
                "Network plan changes an unrelated or unresolved platform output")
        before, after = copy.deepcopy(change["before"]), copy.deepcopy(change["after"])
        require(after.pop("enable_network_policy_controller", None) is (not rollback),
                "Network output does not match selected controller setting")
        before.pop("enable_network_policy_controller", None)
        require(before == after, "Network plan changes unrelated retained platform configuration")
    changes = guard.non_no_op_changes(document)
    scope = "network-policy-controller-rollback" if rollback else "network-policy-controller"
    if changes:
        require(len(changes) == 1, "Network plan changes resources outside the controller")
        guard.verify_change(changes[0], guard.SCOPES[scope])
        return changes[0]["change"]["actions"]
    selected = [row for row in rows if row["address"] == TARGET]
    require(not rollback and len(selected) == 1, "Network rollback must remove the owned controller")
    # Verify the exact object even on an idempotent no-op, using the same guard.
    check = copy.deepcopy(selected[0])
    check["change"]["actions"] = ["update"]
    guard.verify_change(check, guard.SCOPES[scope])
    return ["no-op"]


def retained_state(before, after, *, rollback=False):
    require(before["lineage"] == after["lineage"], "Original platform lineage changed")
    old, new = resources(before), resources(after)
    old.pop(TARGET, None)
    new.pop(TARGET, None)
    require(old == new, "Unrelated original platform resources changed during network preparation")
    # Targeted Terraform may omit unrelated root outputs. Existing outputs must
    # remain exact except for the explicitly selected controller setting.
    left, right = copy.deepcopy(before.get("outputs", {})), copy.deepcopy(after.get("outputs", {}))
    for outputs in (left, right):
        outputs.get("release_configuration", {}).get("value", {}).pop("enable_network_policy_controller", None)
    require(left == right, "Unrelated original platform outputs changed")
    require((TARGET not in resources(after)) == rollback, "Controller state does not match the selected operation")
    require(after.get("outputs", {}).get("release_configuration", {}).get("value", {}).get("enable_network_policy_controller") is (not rollback),
            "Original platform state must retain the selected controller setting")


def requires_apply(document):
    return bool(guard.non_no_op_changes(document)) or any(c.get("actions") != ["no-op"] for c in document.get("output_changes", {}).values())


def endpoint_coverage(review, endpoints):
    """Bind reconciled endpoints to reviewed NetworkPolicy owners and live pod IPs."""
    missing, unexercised, covered = [], [], []
    for policy in review["policies"]:
        meta = policy["metadata"]
        ref = {key: meta[key] for key in ("name", "namespace")}
        pods = [p for p in review["selected_pods"] if p["metadata"]["namespace"] == meta["namespace"]
                and meta["name"] in p["policies"]]
        eligible = [p for p in pods if not p["host_network"] and p["phase"] == "Running" and p["pod_ip"] and p["host_ip"]]
        label = meta["namespace"] + "/" + meta["name"]
        if not eligible:
            unexercised.append(label)
            continue
        actual = set()
        for endpoint in endpoints:
            em, spec = endpoint.get("metadata", {}), endpoint.get("spec", {})
            # The installed v1alpha1 CRD puts name/namespace in policyRef and
            # the policy UID in the ordinary Kubernetes ownerReference.
            if (em.get("namespace") != meta["namespace"] or spec.get("policyRef") != ref
                    or spec.get("podSelector", {}) != policy["spec"].get("podSelector", {})
                    or not any(o.get("apiVersion") == "networking.k8s.io/v1" and o.get("kind") == "NetworkPolicy"
                               and o.get("name") == meta["name"] and o.get("uid") == meta["uid"]
                               for o in em.get("ownerReferences", []))):
                continue
            actual.update((p.get("namespace"), p.get("name"), p.get("podIP"), p.get("hostIP"))
                          for p in spec.get("podSelectorEndpoints", []))
        expected = {(p["metadata"]["namespace"], p["metadata"]["name"], p["pod_ip"], p["host_ip"]) for p in eligible}
        (covered if expected <= actual else missing).append(label)
    return {"complete": not missing, "covered_policies": covered, "missing_policies": missing,
            "unexercised_policies": unexercised,
            "unexercised_pods": [p["metadata"]["namespace"] + "/" + p["metadata"]["name"]
                for p in review["selected_pods"] if p["host_network"] or p["phase"] != "Running" or not p["pod_ip"] or not p["host_ip"]]}


class Installer(door.Installer):
    def record(self, stage, result):
        self.receipt["stages"][stage] = result
        private_json(self.work / "worker-network-install.json", self.receipt)
        print(f"Worker network: {stage} {result.get('status', 'complete')}", flush=True)

    def read_controller(self):
        raw = self.kubectl(["get", "configmap", "amazon-vpc-cni", "-n", "kube-system", "--ignore-not-found", "-o", "json"], label="controller")
        return json.loads(raw) if raw.strip() else None

    def read_inventory(self):
        documents = [json.loads(self.kubectl(["get", kind, *flags, "-o", "json"], label=label))
                     for label, kind, flags in (("policies", "networkpolicies", ["-A"]), ("pods", "pods", ["-A"]),
                         ("namespaces", "namespaces", []), ("nodeclasses", "nodeclasses.eks.amazonaws.com", []))]
        return {"schema_version": 1, "account_id": self.account, "environment": self.args.env,
                "region": self.args.region, "cluster_arn": self.cluster["arn"], "backend": self.backend,
                "source_sha": self.source, "operation": "rollback" if self.args.rollback else "enable",
                **inventory(*documents)}

    def verify_cluster(self):
        live = self.client("eks").describe_cluster(name=self.cluster["name"])["cluster"]
        door.verify_eks_binding(self.platform, live, account=self.account, region=self.args.region)
        fields = ("arn", "name", "endpoint", "identity", "resourcesVpcConfig", "computeConfig", "version", "status")
        require(all(live.get(k) == self.cluster.get(k) for k in fields), "Original Auto Mode cluster configuration changed")

    def discover(self):
        self.account, self.principal = self.args.account, self.identity()
        self.bucket = f"adp-terraform-state-{self.account}"
        self.source = self.command(["git", "rev-parse", "HEAD"], cwd=ROOT, label="source").strip()
        paths = ["platform/infra", "platform/scripts/upgrade-state.py", "platform/scripts/upgrade-network.py",
                 "platform/scripts/capacity_subnets.py", "config/release-defaults", ".github/scripts/verify_scoped_plan.py",
                 "modules/agent-context/scripts", "modules/source-control/gitlab/scripts/deploy-gitlab.py"]
        require(not self.command(["git", "status", "--porcelain", "--untracked-files=all", "--", *paths], cwd=ROOT, label="source-status").strip(),
                "Commit the selected network preparation source before planning")
        self.platform = self.read_state(f"{self.args.env}/platform/terraform.tfstate", "platform")
        self.cluster = self.client("eks").describe_cluster(name=common.state_output(self.platform, "eks_cluster_name"))["cluster"]
        require(self.cluster["status"] == "ACTIVE" and self.cluster.get("computeConfig", {}).get("enabled") is True,
                "Network preparation requires the original active EKS Auto Mode cluster")
        self.verify_cluster()
        self.command(["aws", "eks", "update-kubeconfig", "--name", self.cluster["name"], "--region", self.args.region,
                      "--kubeconfig", self.work / "kubeconfig"], label="kubeconfig")
        owned_controller(self.platform, self.read_controller())
        saved = common.state_output(self.platform, "release_configuration")
        allowed = set(json.loads((ROOT / "config/release-defaults/preserved-inputs.json").read_text())["platform"])
        require(isinstance(saved, dict) and bool(saved) and not set(saved) - allowed,
                "Network preparation requires the platform's retained release configuration")
        self.variables = {**saved, **upgrade.preserve_access(self.platform, self.cluster),
                          "environment": self.args.env, "aws_region": self.args.region,
                          "enable_network_policy_controller": not self.args.rollback,
                          "capacity_existing_cluster": self.cluster["name"],
                          "ecr_repository_encryption": upgrade.repository_encryption(self.platform),
                          "retained_upgrade_kms_key_ids": [a["id"] for r, a in upgrade.resources(self.platform, "aws_kms_key")
                                                          if not r.get("module") and r["name"] == "retained_upgrade"]}
        additions = upgrade.capacity_subnets.live_additions(self.platform, self.cluster["resourcesVpcConfig"]["subnetIds"])
        subnets = self.client("ec2").describe_subnets(SubnetIds=sorted(additions))["Subnets"] if additions else []
        self.variables["additional_private_subnet_ids_by_az"] = upgrade.capacity_subnets.as_zone_map({s["SubnetId"]: s["AvailabilityZone"] for s in subnets})
        self.backend = {"bucket": self.bucket, "key": f"{self.args.env}/platform/terraform.tfstate",
                        "region": self.args.region, "encrypt": True, "dynamodb_table": "adp-terraform-locks"}
        private_json(self.work / "platform.tfvars.json", self.variables)
        private_json(self.work / "backend.json", self.backend)
        self.process_env["TF_DATA_DIR"] = str(self.work / "terraform-data")
        self.review = self.read_inventory()
        private_json(self.work / "network-policy-review.json", self.review)
        self.review_sha = sha(self.review)
        self.receipt.update(account_id=self.account, principal_arn=self.principal, source_sha=self.source, backend=self.backend,
            operation="rollback" if self.args.rollback else "enable", inventory_sha256=self.review_sha,
            authority_activation=False, iam_changes=False)
        self.record("preflight", {"status": "passed", "inventory_sha256": self.review_sha})

    def verify_before(self):
        require(self.identity() == self.principal, "Network operator identity changed")
        self.verify_cluster()
        raw = self.client("s3").get_object(Bucket=self.bucket, Key=self.backend["key"], ExpectedBucketOwner=self.account)["Body"].read()
        require(hashlib.sha256(raw).hexdigest() == self.receipt["platform_state"]["sha256"], "Original platform state changed; replan network preparation")
        owned_controller(self.platform, self.read_controller())
        require(sha(self.read_inventory()) == self.review_sha, "Live policies or selected pods changed; review a fresh network inventory")

    def plan(self):
        backend = self.work / "backend.tfvars"
        backend.write_text("\n".join(f"{key} = {json.dumps(value)}" for key, value in self.backend.items()) + "\n")
        self.terraform(INFRA, ["init", "-input=false", "-reconfigure", f"-backend-config={backend}"], "network-init")
        saved = self.work / "worker-network.tfplan"
        self.terraform(INFRA, ["plan", "-input=false", "-target=" + TARGET,
                              f"-var-file={self.work / 'platform.tfvars.json'}", f"-out={saved}"], "network-plan")
        document = json.loads(self.terraform(INFRA, ["show", "-json", saved], "network-plan-json"))
        private_json(self.work / "worker-network.plan.json", document)
        self.actions = plan_contract(document, rollback=self.args.rollback)
        self.apply_needed = requires_apply(document)
        self.plan_sha = common.digest(saved)
        self.verify_before()
        self.record("plan", {"status": "passed", "sha256": self.plan_sha, "target": TARGET, "actions": self.actions,
                             "apply_needed": self.apply_needed, "unselected_unknown_checks": unselected_checks(document)})
        return saved

    def apply(self, saved):
        require(self.args.reviewed_inventory_sha256 == self.review_sha, "Review network-policy-review.json and pass its recorded --reviewed-inventory-sha256")
        self.verify_before()
        require(common.digest(saved) == self.plan_sha, "Reviewed network saved plan changed")
        if self.apply_needed:
            self.terraform(INFRA, ["apply", "-input=false", "-auto-approve", saved], "network-apply")
        after = json.loads(self.terraform(INFRA, ["state", "pull"], "network-state-after"))
        private_json(self.work / "platform-state-after.json", after)
        retained_state(self.platform, after, rollback=self.args.rollback)
        owned_controller(after, self.read_controller())
        self.verify_cluster()
        require(sha(self.read_inventory()) == self.review_sha, "Policies, selected pods or NodeClass changed during network preparation")
        # A flag is not enforcement proof. Wait for controller reconciliation;
        # positive/negative traffic and fresh telemetry remain native qualification.
        endpoints, coverage = [], None
        if not self.args.rollback and self.review["policies"]:
            for attempt in range(30):
                endpoints = json.loads(self.kubectl(["get", "policyendpoints", "-A", "-o", "json"], label="policy-endpoints"))["items"]
                coverage = endpoint_coverage(self.review, endpoints)
                if coverage["complete"]:
                    break
                print("Worker network: awaiting PolicyEndpoint reconciliation", flush=True)
                time.sleep(5)
            private_json(self.work / "policy-endpoint-coverage.json", coverage)
            require(coverage["complete"], "Controller has not reconciled reviewed policy owners and selected live pod endpoints; inspect before qualifying workers")
            require(sha(self.read_inventory()) == self.review_sha, "Live network inventory changed during controller reconciliation")
        self.record("apply", {"status": "passed", "lineage": after["lineage"], "serial": after["serial"],
            "policy_endpoint_count": len(endpoints), "policy_endpoint_coverage": coverage, "native_connectivity_qualification": "not_performed"})

    def run(self):
        with (self.work / "installer.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.discover()
            saved = self.plan()
            if self.args.plan_only:
                self.receipt["status"] = "planned"
            else:
                self.apply(saved)
                self.receipt["status"] = "prepared"
            private_json(self.work / "worker-network-install.json", self.receipt)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", required=True)
    parser.add_argument("--env", default="dev")
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument("--work-dir", required=True)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--reviewed-inventory-sha256")
    parser.add_argument("--rollback", action="store_true", help="Explicitly plan/perform removal of the original owned controller")
    args = parser.parse_args(argv)
    installer = None
    try:
        os.umask(0o077)
        directory = Path(args.work_dir).resolve()
        require(not directory.exists() or directory.is_dir() and not any(directory.iterdir()), "Use a fresh private network evidence directory")
        require(os.environ.get("AWS_PROFILE"), "Select the confirmed account with AWS_PROFILE")
        require(re.fullmatch(r"[0-9]{12}", args.account) and re.fullmatch(r"[a-z][a-z0-9-]{0,23}", args.env)
                and re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", args.region), "Invalid network target")
        require(args.plan_only or bool(re.fullmatch(r"[0-9a-f]{64}", args.reviewed_inventory_sha256 or "")),
                "Plan and review the live policy inventory before network preparation")
        installer = Installer(args, {})
        installer.run()
        return 0
    except Exception as error:
        if installer:
            installer.receipt.update(status="failed", error_type=type(error).__name__)
            private_json(installer.work / "worker-network-install.json", installer.receipt)
        print(f"Worker network failed: {error if isinstance(error, (common.InstallError, guard.Refused, ValueError)) else type(error).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
