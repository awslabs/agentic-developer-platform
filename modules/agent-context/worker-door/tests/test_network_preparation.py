"""Portable enforcement preparation keeps review, ownership and plan boundaries."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("worker_network_preparation", ROOT / "modules/agent-context/scripts/prepare-worker-network.py")
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def plan(actions=None):
    return {"errored": False, "checks": [], "resource_changes": [
        {"address": "module.eks.aws_eks_cluster.main", "mode": "managed", "change": {"actions": ["no-op"]}},
        {"address": module.TARGET, "mode": "managed", "change": {"actions": actions or ["create"],
         "after": {"metadata": [{"name": "amazon-vpc-cni", "namespace": "kube-system"}], "data": module.ENABLED},
         "after_unknown": {"metadata": [{"uid": True}]}}}]}


def test_portable_create_and_idempotent_owned_noop_use_exact_guard():
    assert module.plan_contract(plan()) == ["create"]
    assert module.plan_contract(plan(["no-op"])) == ["no-op"]


def test_known_pruned_checks_are_recorded_without_claiming_the_modules_passed():
    p = plan()
    p["checks"] = [{"address": {"to_display": name}, "status": "unknown"} for name in module.UNSELECTED_CHECKS]
    assert module.plan_contract(p) == ["create"]
    assert module.unselected_checks(p) == sorted(module.UNSELECTED_CHECKS)
    p["checks"][0]["status"] = "fail"
    with pytest.raises(module.common.InstallError, match="check"):
        module.plan_contract(p)


@pytest.mark.parametrize("name", sorted(module.UNSELECTED_CHECKS))
def test_unresolved_check_refuses_when_its_consumer_enters_target_graph(name):
    p = plan()
    p["checks"] = [{"address": {"to_display": name}, "status": "unknown"}]
    p["resource_changes"].append({"address": module.UNSELECTED_CHECKS[name][0] + "[0]",
                                  "change": {"actions": ["no-op"]}})
    with pytest.raises(module.common.InstallError, match="check"):
        module.plan_contract(p)


@pytest.mark.parametrize("defect", ["iam", "cluster", "data-read", "replacement", "wrong-name", "extra-key", "unknown", "drift", "deferred", "errored", "check", "missing", "duplicate", "move", "import"])
def test_saved_plan_refuses_collateral_unknowns_and_drift(defect):
    p = plan()
    row = p["resource_changes"][-1]
    if defect in {"iam", "cluster", "data-read"}:
        p["resource_changes"][0] = {"address": {"iam": "aws_iam_role.foreign", "cluster": "module.eks.aws_eks_cluster.main", "data-read": "data.aws_eks_cluster.foreign"}[defect],
            "change": {"actions": ["read"] if defect == "data-read" else ["update"]}}
    elif defect == "replacement":
        row["change"]["actions"] = ["delete", "create"]
    elif defect == "wrong-name":
        row["change"]["after"]["metadata"][0]["name"] = "another-controller"
    elif defect == "extra-key":
        row["change"]["after"]["data"] = {**module.ENABLED, "enable-prefix-delegation": "true"}
    elif defect == "unknown":
        row["change"]["after_unknown"]["data"] = True
    elif defect == "drift":
        p["resource_drift"] = [{"address": "aws_iam_role.foreign"}]
    elif defect == "deferred":
        p["deferred_changes"] = [row]
    elif defect == "errored":
        p["errored"] = True
    elif defect == "check":
        p["checks"] = [{"status": "unknown"}]
    elif defect == "missing":
        p["resource_changes"].pop()
    elif defect == "duplicate":
        p["resource_changes"].append(copy.deepcopy(row))
    elif defect == "move":
        p["resource_changes"][0]["previous_address"] = "module.old.aws_eks_cluster.main"
    elif defect == "import":
        p["resource_changes"][0]["change"]["importing"] = {"id": "unowned-cluster"}
    with pytest.raises((module.common.InstallError, module.guard.Refused)):
        module.plan_contract(p)


def test_rollback_is_exact_original_object_delete_only():
    p = plan(["delete"])
    row = p["resource_changes"][-1]["change"]
    row["before"], row["after"] = row["after"], None
    assert module.plan_contract(p, rollback=True) == ["delete"]
    with pytest.raises((module.common.InstallError, module.guard.Refused)):
        module.plan_contract(p)
    with pytest.raises(module.common.InstallError):
        module.plan_contract(plan(["no-op"]), rollback=True)


def test_only_controller_retained_output_may_change():
    p = plan()
    p["output_changes"] = {"release_configuration": {"actions": ["update"], "before": {
        "vpc_cidr": "10.0.0.0/16", "enable_network_policy_controller": False}, "after": {
        "vpc_cidr": "10.0.0.0/16", "enable_network_policy_controller": True}, "after_unknown": {}}}
    assert module.plan_contract(p) == ["create"]
    p["resource_changes"][-1]["change"]["actions"] = ["no-op"]
    assert module.plan_contract(p) == ["no-op"]
    assert module.requires_apply(p), "The retained setting repair must consume the guarded saved plan"
    assert not module.requires_apply(plan(["no-op"]))
    p["output_changes"]["release_configuration"]["after"]["vpc_cidr"] = "10.10.0.0/16"
    with pytest.raises(module.common.InstallError, match="configuration"):
        module.plan_contract(p)


def state(controller=True):
    value = {"lineage": "original", "resources": [{"type": "aws_iam_role", "name": "retained", "instances": [{"attributes": {"id": "retained-role"}}]}],
        "outputs": {"release_configuration": {"value": {"enable_network_policy_controller": controller, "vpc_cidr": "10.0.0.0/16"}}}}
    if controller:
        value["resources"].append({"module": "module.eks", "type": "kubernetes_config_map", "name": "amazon_vpc_cni", "instances": [
            {"index_key": 0, "attributes": {"metadata": [{"name": "amazon-vpc-cni", "namespace": "kube-system", "uid": "original-uid"}], "data": module.ENABLED}}]})
    return value


def test_controller_requires_live_original_uid_and_exact_data():
    live = {"metadata": {"name": "amazon-vpc-cni", "namespace": "kube-system", "uid": "original-uid"}, "data": module.ENABLED}
    module.owned_controller(state(), live)
    module.owned_controller(state(False), None)
    for before, actual in [(state(False), live), (state(), None), (state(), {**live, "data": {}}),
                           (state(), {**live, "metadata": {**live["metadata"], "uid": "new-uid"}})]:
        with pytest.raises(module.common.InstallError):
            module.owned_controller(before, actual)


@pytest.mark.parametrize("defect", ["lineage", "iam", "output", "deposed", "missing-controller", "stale-setting"])
def test_retained_original_state_verification_rejects_other_mutations(defect):
    before, after = state(False), state()
    if defect == "lineage":
        after["lineage"] = "replacement"
    elif defect == "iam":
        after["resources"][0]["instances"][0]["attributes"]["id"] = "other-role"
    elif defect == "output":
        after["outputs"]["release_configuration"]["value"]["vpc_cidr"] = "10.10.0.0/16"
    elif defect == "deposed":
        after["resources"][0]["instances"][0]["deposed"] = "old"
    elif defect == "stale-setting":
        after["outputs"]["release_configuration"]["value"]["enable_network_policy_controller"] = False
    else:
        after = state(False)
    with pytest.raises(module.common.InstallError):
        module.retained_state(before, after)


def test_state_closure_allows_only_selected_controller_and_setting():
    before, after = state(False), state()
    after["outputs"]["release_configuration"]["value"]["enable_network_policy_controller"] = True
    module.retained_state(before, after)
    module.retained_state(after, before, rollback=True)


def fixtures():
    policies = {"items": [{"metadata": {"namespace": "sandbox", "name": "deny", "uid": "policy-uid"},
                           "spec": {"podSelector": {"matchExpressions": [{"key": "role", "operator": "In", "values": ["sleeper"]}]}, "policyTypes": ["Egress"]}}]}
    pods = {"items": [{"metadata": {"namespace": "sandbox", "name": "sleep-1", "uid": "pod-uid", "labels": {"role": "sleeper"}, "resourceVersion": "1"},
                      "spec": {"containers": [{"name": "sleep", "image": "image@sha256:123", "command": ["sleep", "3600"]}]},
                      "status": {"phase": "Running", "podIP": "10.0.1.8", "hostIP": "10.0.1.2"}}]}
    return policies, pods, {"items": [{"metadata": {"name": "sandbox", "uid": "namespace-uid", "labels": {"team": "one"}}}]}, {"items": []}


def test_inventory_exposes_intentional_denial_without_broadening_and_binds_live_changes():
    docs = fixtures()
    original = module.inventory(*docs)
    assert original["selected_pods"][0]["egress_isolated_without_allow"]
    assert original["selected_pods"][0]["containers"][0]["command"] == ["sleep", "3600"]
    docs[1]["items"][0]["metadata"]["resourceVersion"] = "2"
    assert module.inventory(*docs) == original
    docs[1]["items"][0]["spec"]["containers"][0]["env"] = [{"name": "NEW_SETTING", "value": "changed"}]
    assert module.sha(module.inventory(*docs)) != module.sha(original)


def test_collector_policy_must_precede_enablement():
    docs = fixtures()
    docs[0]["items"][0]["metadata"].update(namespace="adp-agents", name="default-deny-egress")
    with pytest.raises(module.common.InstallError, match="collector"):
        module.inventory(*docs)


@pytest.mark.parametrize("operator,labels,expected", [("In", {}, False), ("NotIn", {}, True), ("Exists", {}, False),
    ("DoesNotExist", {}, True), ("In", {"team": "a"}, True), ("NotIn", {"team": "a"}, False)])
def test_kubernetes_expression_selectors(operator, labels, expected):
    assert module.select({"matchExpressions": [{"key": "team", "operator": operator, "values": ["a"]}]}, labels) == expected


def test_apply_refuses_unreviewed_inventory_before_any_terraform_call(tmp_path):
    i = object.__new__(module.Installer)
    i.args = SimpleNamespace(reviewed_inventory_sha256="old", rollback=False)
    i.review_sha = "new"
    i.terraform = lambda *a: pytest.fail("Terraform must not run before reviewed inventory matches")
    with pytest.raises(module.common.InstallError, match="Review"):
        i.apply(tmp_path / "plan")


@pytest.mark.parametrize("repair_output", [False, True])
def test_noop_preparation_applies_only_when_retained_setting_needs_repair(tmp_path, repair_output):
    i = object.__new__(module.Installer)
    i.args = SimpleNamespace(reviewed_inventory_sha256="review", rollback=False)
    i.review_sha, i.actions, i.work = "review", ["no-op"], tmp_path
    i.apply_needed = repair_output
    saved = tmp_path / "plan"
    saved.write_text("saved-plan")
    i.plan_sha = module.common.digest(saved)
    i.platform = state()
    i.platform["serial"] = 4
    after = copy.deepcopy(i.platform)
    if repair_output:
        i.platform["outputs"]["release_configuration"]["value"]["enable_network_policy_controller"] = False
    i.verify_before = lambda: None
    i.verify_cluster = lambda: None
    i.read_controller = lambda: {"metadata": {"name": "amazon-vpc-cni", "namespace": "kube-system", "uid": "original-uid"}, "data": module.ENABLED}
    i.review = {"policies": []}
    i.read_inventory = lambda: i.review
    i.review_sha = module.sha(i.review)
    i.args.reviewed_inventory_sha256 = i.review_sha
    calls = []
    def terraform(root, args, label):
        calls.append(args)
        assert args == ["state", "pull"] or repair_output and args == ["apply", "-input=false", "-auto-approve", saved]
        return json.dumps(after)
    i.terraform, i.record = terraform, lambda *a: None
    i.apply(saved)
    assert calls == ([["apply", "-input=false", "-auto-approve", saved]] if repair_output else []) + [["state", "pull"]]


def test_endpoint_coverage_requires_exact_policy_owner_and_reviewed_live_pod_addresses():
    review = module.inventory(*fixtures())
    policy = review["policies"][0]
    endpoint = {"metadata": {"namespace": "sandbox", "ownerReferences": [{"apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy", "name": "deny", "uid": "policy-uid"}]}, "spec": {
        "policyRef": {"name": "deny", "namespace": "sandbox"}, "podSelector": policy["spec"]["podSelector"],
        "podSelectorEndpoints": [{"namespace": "sandbox", "name": "sleep-1", "podIP": "10.0.1.8", "hostIP": "10.0.1.2"}]}}
    assert module.endpoint_coverage(review, [endpoint])["complete"]
    assert not module.endpoint_coverage(review, [])["complete"]
    for defect in ["uid", "policy", "pod-ip", "namespace", "selector"]:
        changed = copy.deepcopy(endpoint)
        if defect == "uid":
            changed["metadata"]["ownerReferences"][0]["uid"] = "stale-policy-uid"
        elif defect == "policy":
            changed["spec"]["policyRef"]["name"] = "unrelated"
        elif defect == "pod-ip":
            changed["spec"]["podSelectorEndpoints"][0]["podIP"] = "10.0.1.99"
        elif defect == "namespace":
            changed["metadata"]["namespace"] = "another"
        else:
            changed["spec"]["podSelector"] = {}
        assert not module.endpoint_coverage(review, [changed])["complete"]
    review["selected_pods"] = []
    assert module.endpoint_coverage(review, []) == {"complete": True, "covered_policies": [],
        "missing_policies": [], "unexercised_policies": ["sandbox/deny"], "unexercised_pods": []}


def test_pending_pods_are_unexercised_without_counting_missing_addresses_as_reconciled():
    docs = fixtures()
    docs[1]["items"][0]["status"] = {"phase": "Pending"}
    result = module.endpoint_coverage(module.inventory(*docs), [])
    assert result["covered_policies"] == []
    assert result["unexercised_policies"] == ["sandbox/deny"]
    assert result["unexercised_pods"] == ["sandbox/sleep-1"]


def test_real_terraform_target_retains_selected_output_and_repairs_stale_setting(tmp_path):
    # Terraform drops outputs that depend only on variables from a targeted
    # plan. Exercise the resource-derived output chain with its built-in local
    # provider: no cloud credentials, fake provider, or state mutation in AWS.
    assert "enable_network_policy_controller       = module.eks.network_policy_controller_enabled" in (ROOT / "platform/infra/release-configuration.tf").read_text()
    assert "length(kubernetes_config_map.amazon_vpc_cni) > 0" in (ROOT / "platform/infra/modules/eks/outputs.tf").read_text()
    (tmp_path / "eks").mkdir()
    (tmp_path / "main.tf").write_text('''
variable "enabled" { type = bool }
resource "terraform_data" "retained" { input = "keep" }
module "eks" {
  source = "./eks"
  enabled = var.enabled
}
output "release_configuration" {
  value = { enable_network_policy_controller = module.eks.network_policy_controller_enabled }
}
''')
    (tmp_path / "eks/main.tf").write_text('''
variable "enabled" { type = bool }
resource "terraform_data" "controller" {
  count = var.enabled ? 1 : 0
  input = "enabled"
}
output "network_policy_controller_enabled" { value = length(terraform_data.controller) > 0 }
''')
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TF_VAR_", "TF_CLI_ARGS")) and k not in {"TF_DATA_DIR", "TF_WORKSPACE"}}
    def tf(*args):
        r = subprocess.run(["terraform", *args], cwd=tmp_path, env=env, text=True, capture_output=True, timeout=45)
        assert r.returncode == 0, r.stdout + r.stderr
        return r.stdout
    tf("init", "-backend=false", "-input=false")
    tf("apply", "-input=false", "-auto-approve", "-var=enabled=false")
    before = json.loads(tf("state", "pull"))
    for selected, repair in [(True, False), (True, True), (False, False)]:
        if repair:
            # Reproduce a prior scoped apply that left its root output stale.
            path = tmp_path / "terraform.tfstate"
            stale = json.loads(path.read_text())
            stale["outputs"]["release_configuration"]["value"]["enable_network_policy_controller"] = False
            path.write_text(json.dumps(stale))
        tf("plan", "-input=false", "-target=module.eks.terraform_data.controller[0]",
           "-var=enabled=" + str(selected).lower(), "-out=saved.tfplan")
        document = json.loads(tf("show", "-json", "saved.tfplan"))
        assert document["output_changes"]["release_configuration"]["after"]["enable_network_policy_controller"] is selected
        if repair:
            assert all(row["change"]["actions"] == ["no-op"] for row in document["resource_changes"])
            assert module.requires_apply(document)
        tf("apply", "-input=false", "-auto-approve", "saved.tfplan")
        after = json.loads(tf("state", "pull"))
        assert after["lineage"] == before["lineage"]
        assert next(r for r in after["resources"] if r["name"] == "retained") == before["resources"][0]
        assert after["outputs"]["release_configuration"]["value"]["enable_network_policy_controller"] is selected
