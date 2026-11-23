"""Portable enforcement preparation keeps review, ownership and plan boundaries."""
import copy
import importlib.util
import json
from pathlib import Path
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


@pytest.mark.parametrize("defect", ["iam", "cluster", "data-read", "replacement", "wrong-name", "extra-key", "unknown", "drift", "deferred", "errored", "check", "missing", "duplicate"])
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
    p["output_changes"]["release_configuration"]["after"]["vpc_cidr"] = "10.10.0.0/16"
    with pytest.raises(module.common.InstallError, match="configuration"):
        module.plan_contract(p)


def state(controller=True):
    value = {"lineage": "original", "resources": [{"type": "aws_iam_role", "name": "retained", "instances": [{"attributes": {"id": "retained-role"}}]}],
        "outputs": {"release_configuration": {"value": {"enable_network_policy_controller": False, "vpc_cidr": "10.0.0.0/16"}}}}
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


@pytest.mark.parametrize("defect", ["lineage", "iam", "output", "deposed", "missing-controller"])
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
                      "spec": {"containers": [{"name": "sleep", "image": "image@sha256:123", "command": ["sleep", "3600"]}]}, "status": {"phase": "Running"}}]}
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


def test_noop_preparation_never_calls_terraform_apply(tmp_path):
    i = object.__new__(module.Installer)
    i.args = SimpleNamespace(reviewed_inventory_sha256="review", rollback=False)
    i.review_sha, i.actions, i.work = "review", ["no-op"], tmp_path
    saved = tmp_path / "plan"
    saved.write_text("saved-plan")
    i.plan_sha = module.common.digest(saved)
    i.platform = state()
    i.platform["serial"] = 4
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
        assert args == ["state", "pull"]
        return json.dumps(i.platform)
    i.terraform, i.record = terraform, lambda *a: None
    i.apply(saved)
    assert calls == [["state", "pull"]]
