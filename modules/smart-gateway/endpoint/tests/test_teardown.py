"""Retirement rejects foreign owners and consumers before any destructive call."""

import argparse
import copy
import importlib.util
import json
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("smart_endpoint_retirement", APP / "scripts/teardown.py")
t = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(t)
REGISTRY = "123456789012.dkr.ecr.us-east-1.amazonaws.com"
ROLE = "arn:aws:iam::123456789012:role/adp-dev-smart-endpoint-reconciler"


def deployed(name="von"):
    expected = next(o for o in t.canonical(APP / "k8s") if o["kind"] == "Deployment" and o["metadata"]["name"] == name)
    raw = json.dumps(expected)
    for placeholder, repo in (("REPLACE_WITH_SMART_GATEWAY_VON_IMAGE", "smart-gateway-von"),
                              ("REPLACE_WITH_SMART_ENDPOINT_RECONCILER_IMAGE", t.RECONCILER)):
        raw = raw.replace(placeholder, REGISTRY + "/" + repo + "@sha256:" + "a" * 64)
    actual = json.loads(raw)
    actual["metadata"].update(uid="original-" + name, resourceVersion="7")
    return expected, actual


def item(kind, name, *, owner=None, namespace=t.NAMESPACE):
    versions = {"ReplicaSet": "apps/v1", "Deployment": "apps/v1", "EndpointSlice": "discovery.k8s.io/v1",
                "PolicyEndpoint": "networking.k8s.aws/v1alpha1", "NetworkPolicy": "networking.k8s.io/v1"}
    result = {"apiVersion": versions.get(kind, "v1"), "kind": kind,
              "metadata": {"name": name, "namespace": namespace, "uid": kind + "-" + name, "resourceVersion": "4"}}
    if owner:
        result["metadata"]["ownerReferences"] = [{"kind": owner["kind"], "uid": owner["metadata"]["uid"], "controller": True}]
    return result


def test_canonical_runtime_set_and_pinned_same_account_images():
    assert len(t.canonical(APP / "k8s")) == 8
    for name in ("von", t.RECONCILER):
        expected, actual = deployed(name)
        t.validate_runtime(expected, actual, REGISTRY, ROLE)
        actual["spec"]["template"]["spec"]["containers"][0]["image"] = "another-registry/owned-name:latest"
        with pytest.raises(ValueError, match="state-owned repository"):
            t.validate_runtime(expected, actual, REGISTRY, ROLE)


def test_node_quantity_normalizes_proven_api_type_without_ignoring_drift():
    original = {"kind": "NodePool", "spec": {"limits": {"nvidia.com/gpu": "1"}}}
    live = {"kind": "NodePool", "spec": {"limits": {"nvidia.com/gpu": 1}}}
    assert t.subset(t.node_manifest(original), t.node_manifest(live))
    live["spec"]["limits"]["nvidia.com/gpu"] = 2
    assert not t.subset(t.node_manifest(original), t.node_manifest(live))
    assert original["spec"]["limits"]["nvidia.com/gpu"] == "1"


def test_pod_gpu_quantity_normalizes_api_string_but_refuses_changed_capacity():
    expected, actual = deployed()
    for field in ("requests", "limits"):
        actual["spec"]["template"]["spec"]["containers"][0]["resources"][field]["nvidia.com/gpu"] = "1"
    t.validate_runtime(expected, actual, REGISTRY, ROLE)
    actual["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]["nvidia.com/gpu"] = "2"
    with pytest.raises(ValueError, match="canonical source"):
        t.validate_runtime(expected, actual, REGISTRY, ROLE)


def test_active_gpu_or_unrecognized_container_is_not_a_retirement_shortcut():
    expected, actual = deployed()
    actual["spec"]["replicas"] = 1
    with pytest.raises(ValueError, match="Disable the Smart Endpoint"):
        t.validate_runtime(expected, actual, REGISTRY, ROLE)
    actual["spec"]["replicas"] = 0
    actual["spec"]["template"]["spec"]["containers"].append({"name": "retained", "image": "retained"})
    with pytest.raises(ValueError, match="unknown container"):
        t.validate_runtime(expected, actual, REGISTRY, ROLE)


def test_service_account_arn_must_match_original_state_owner():
    expected = next(o for o in t.canonical(APP / "k8s") if o["kind"] == "ServiceAccount")
    actual = copy.deepcopy(expected)
    actual["metadata"].update(uid="original", resourceVersion="1")
    actual["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] = ROLE
    t.validate_runtime(expected, actual, REGISTRY, ROLE)
    actual["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] = ROLE + "-other"
    with pytest.raises(ValueError, match="canonical source"):
        t.validate_runtime(expected, actual, REGISTRY, ROLE)


def test_namespace_accepts_only_canonical_objects_and_verified_generated_children():
    _, deployment = deployed()
    replica = item("ReplicaSet", "owned", owner=deployment)
    pod = item("Pod", "owned", owner=replica)
    default = item("ServiceAccount", "default")
    ca = dict(item("ConfigMap", "kube-root-ca.crt"), data={"ca.crt": "cluster-cert"})
    t.check_namespace([deployment, replica, pod, default, ca], [deployment], "cluster-cert")
    # A claimed ownerReference does not authorize deleting a retained secret/CR.
    for extra in (item("Secret", "retained", owner=deployment), item("ConfigMap", "user-data")):
        with pytest.raises(ValueError, match="Unknown Smart Endpoint namespace resource"):
            t.check_namespace([deployment, replica, pod, extra], [deployment], "cluster-cert")
    ca["data"]["ca.crt"] = "another-cluster"
    with pytest.raises(ValueError, match="Unknown"):
        t.check_namespace([ca], [], "cluster-cert")


def test_eks_policy_endpoint_must_belong_to_exact_owned_policy_and_selector():
    policy = item("NetworkPolicy", "von-classifier-ingress")
    policy["spec"] = {"podSelector": {"matchLabels": {"app": "von"}}}
    endpoint = item("PolicyEndpoint", "generated", owner=policy)
    endpoint["spec"] = {"podSelector": policy["spec"]["podSelector"],
                        "policyRef": {"name": "von-classifier-ingress", "namespace": t.NAMESPACE}}
    t.check_namespace([policy, endpoint], [policy], "ca")
    endpoint["spec"]["policyRef"]["name"] = "retained-policy"
    with pytest.raises(ValueError, match="PolicyEndpoint differs"):
        t.check_namespace([policy, endpoint], [policy], "ca")
    endpoint["metadata"]["ownerReferences"][0]["uid"] = "another-policy"
    with pytest.raises(ValueError, match="Unknown"):
        t.check_namespace([policy, endpoint], [policy], "ca")


@pytest.mark.parametrize("spec", [
    {"containers": [{"image": REGISTRY + "/smart-gateway-von:old"}]},
    {"serviceAccountName": t.RECONCILER},
    {"nodeSelector": {"karpenter.sh/nodepool": t.POOL}},
    {"containers": [{"resources": {"requests": {"nvidia.com/gpu": "1"}}}]},
])
def test_unknown_paused_or_live_workload_consumers_are_refused(spec):
    workload = item("Deployment", "retained", namespace="adp-gateway")
    workload["spec"] = {"replicas": 0, "template": {"spec": spec}}
    with pytest.raises(ValueError, match="Unknown runtime"):
        t.check_workload_consumers([workload], [], REGISTRY)


def test_known_deployment_children_and_other_explicit_gpu_pool_are_preserved():
    _, deployment = deployed()
    replica = item("ReplicaSet", "owned", owner=deployment)
    replica["spec"] = copy.deepcopy(deployment["spec"])
    pod = item("Pod", "owned", owner=replica)
    pod["spec"] = copy.deepcopy(deployment["spec"]["template"]["spec"])
    unrelated = item("Pod", "other")
    unrelated["spec"] = {"nodeSelector": {"karpenter.sh/nodepool": "other-pool"},
                         "containers": [{"resources": {"limits": {"nvidia.com/gpu": 1}}}]}
    t.check_workload_consumers([deployment, replica, pod, unrelated], [deployment], REGISTRY)


def retirement(tmp_path):
    args = argparse.Namespace(account="123456789012", region="us-east-1", environment="dev",
                              output_dir=str(tmp_path), kubeconfig="private-kubeconfig")
    return t.Retirement(args)


def test_retained_gateway_uses_canonical_identity_across_label_versions(tmp_path, monkeypatch):
    op = retirement(tmp_path)
    namespace = item("Namespace", "adp-gateway", namespace="")
    gateway = item("Deployment", "bedrockgateway", namespace="adp-gateway")
    gateway["metadata"]["labels"] = {"app.kubernetes.io/name": "bedrockgateway"}
    gateway["spec"] = {"replicas": 1}
    objects = {t.key(o): o for o in (namespace, gateway)}
    monkeypatch.setattr(op, "get", lambda *identity: objects[identity])
    assert op.retained()["gateway"]["metadata"]["uid"] == gateway["metadata"]["uid"]


def test_conditional_deletion_stops_reconciler_before_von_and_binds_fresh_rv(tmp_path, monkeypatch):
    op = retirement(tmp_path)
    original = [deployed(t.RECONCILER)[1], deployed()[1]]
    live = {t.key(o): copy.deepcopy(o) for o in original}
    # Status-only changes may advance resourceVersion; DELETE still uses its fresh value.
    for obj in live.values():
        obj["metadata"]["resourceVersion"] = "12"
        obj["status"] = {"observedGeneration": 1}
    calls = []
    monkeypatch.setattr(op, "get", lambda *identity: live.get(identity, {}))

    def delete(*args):
        assert args[:2] == ("delete", "--raw")
        options = json.loads(Path(args[-1]).read_text())
        path = args[2]
        current = next(k for k in live if path.endswith("/" + k[-1]))
        assert options["preconditions"] == {"uid": live[current]["metadata"]["uid"], "resourceVersion": "12"}
        assert options["propagationPolicy"] == "Foreground"
        calls.append(current)
        live.pop(current)
        return "{}"

    monkeypatch.setattr(op, "kube", delete)
    op.delete_runtime(original)
    assert calls == [t.key(original[0]), t.key(original[1])]


@pytest.mark.parametrize("field,value", [("uid", "replacement"), ("replicas", 2)])
def test_replaced_or_changed_runtime_never_reaches_delete(tmp_path, monkeypatch, field, value):
    op = retirement(tmp_path)
    original = deployed(t.RECONCILER)[1]
    current = copy.deepcopy(original)
    current["metadata" if field == "uid" else "spec"][field] = value
    monkeypatch.setattr(op, "get", lambda *identity: current if identity == t.key(original) else {})
    monkeypatch.setattr(op, "kube", lambda *a: pytest.fail("unexpected mutation"))
    with pytest.raises(ValueError, match="changed since reviewed"):
        op.delete_runtime([original])


def test_new_unknown_namespace_content_refuses_final_cascade(tmp_path, monkeypatch):
    op = retirement(tmp_path)
    namespace = item("Namespace", t.NAMESPACE, namespace="")
    op.ca = "cluster-cert"
    monkeypatch.setattr(op, "get", lambda *identity: namespace if identity == t.key(namespace) else {})
    monkeypatch.setattr(op, "namespace_objects", lambda: [item("Secret", "new-user-secret")])
    monkeypatch.setattr(op, "kube", lambda *a: pytest.fail("unexpected mutation"))
    with pytest.raises(ValueError, match="Unknown"):
        op.delete_runtime([namespace])


def proposal(actions=None, identity="original"):
    attrs = {"id": "owned-role", "name": "owned-role", "unique_id": "original"}
    state = {"resources": [{"mode": "managed", "type": "aws_iam_role", "name": "image_build",
                            "instances": [{"attributes": attrs}]}]}
    plan = {"resource_changes": [{"address": "aws_iam_role.image_build", "type": "aws_iam_role",
             "change": {"actions": actions or ["delete"], "before": dict(attrs, unique_id=identity)}}]}
    return state, plan


def test_plan_gate_binds_original_addresses_and_role_identity():
    shared = t.engine()
    state, plan = proposal()
    assert len(t.validate_plan(shared, plan, state, {"aws_iam_role.image_build"})) == 1
    for actions in (["create"], ["update"], ["delete", "create"]):
        state, plan = proposal(actions)
        with pytest.raises(shared.TeardownError, match="Non-delete"):
            t.validate_plan(shared, plan, state, {"aws_iam_role.image_build"})
    state, plan = proposal(identity="replacement")
    with pytest.raises(ValueError, match="ownership changed"):
        t.validate_plan(shared, plan, state, {"aws_iam_role.image_build"})
    with pytest.raises(ValueError, match="unfamiliar"):
        t.validate_plan(shared, plan, state, set())
