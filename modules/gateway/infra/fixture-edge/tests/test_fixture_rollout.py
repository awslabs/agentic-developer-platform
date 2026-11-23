"""Adversarial snapshots for the old-Ready-Pod/failed-replacement regression."""
import copy
import importlib.util
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / "scripts" / "fixture_rollout.py"
spec = importlib.util.spec_from_file_location("fixture_rollout", PATH)
rollout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rollout)


@pytest.fixture
def snapshot():
    template = {"metadata": {"labels": {"app": "fixture"},
                             "annotations": dict(rollout.INSTRUMENTATION_OPT_OUT)},
                "spec": {"containers": [{"name": "bedrockgateway", "image": "gateway@sha256:" + "a" * 64,
                    "env": [{"name": "BG_APIGW_PROVENANCE_SECRET", "valueFrom": {"secretKeyRef": {
                        "name": "w2-fixture-provenance-nonce", "key": "BG_APIGW_PROVENANCE_SECRET"}}},
                        {"name": "BG_TRUST_APIGW_HEADERS", "value": "true"}]}]}}
    d = {"metadata": {"name": "fixture", "namespace": "adp-gateway", "uid": "original-deploy", "generation": 2,
                      "annotations": {**rollout.INSTRUMENTATION_OPT_OUT, "deployment.kubernetes.io/revision": "2"}},
         "spec": {"replicas": 1, "template": copy.deepcopy(template)},
         "status": {"observedGeneration": 2, "replicas": 1, "updatedReplicas": 1, "readyReplicas": 1, "availableReplicas": 1}}
    rs = {"metadata": {"name": "fixture-rs", "uid": "current-rs", "namespace": "adp-gateway",
                       "annotations": {"deployment.kubernetes.io/revision": "2"},
                       "ownerReferences": [{"kind": "Deployment", "uid": "original-deploy", "controller": True}]},
          "spec": {"replicas": 1, "template": copy.deepcopy(template)}}
    rs["spec"]["template"]["metadata"]["labels"]["pod-template-hash"] = "hash-current"
    pod = {"metadata": {**copy.deepcopy(template["metadata"]), "name": "current-pod", "uid": "pod-uid", "namespace": "adp-gateway",
                        "ownerReferences": [{"kind": "ReplicaSet", "uid": "current-rs", "controller": True}]},
           "spec": copy.deepcopy(template["spec"]), "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]}}
    return [copy.deepcopy(d), d, {"items": [rs]}, {"items": [pod]}, "w2-fixture-provenance-nonce"]


def test_current_pod_owned_by_current_original_deployment_rs_passes(snapshot):
    result = rollout.verify_readiness(*snapshot)
    assert result["status"] == "current_pod_trust_ready"
    assert result["pod_uids"] == ["pod-uid"]
    assert result["generation"] == 2


def test_available_old_pod_after_failed_create_is_not_ready(snapshot):
    # Actual live failure shape: observed generation 2, old Ready 1, unavailable 1,
    # no updatedReplicas. Health and the desired Secret reference still look good.
    snapshot[1]["status"] = {"observedGeneration": 2, "replicas": 1, "readyReplicas": 1,
        "availableReplicas": 1, "unavailableReplicas": 1,
        "conditions": [{"type": "ReplicaFailure", "status": "True", "reason": "FailedCreate"}]}
    pod = snapshot[3]["items"][0]
    pod["metadata"]["ownerReferences"][0]["uid"] = "old-rs"
    pod["spec"]["containers"][0]["env"][0]["valueFrom"]["secretKeyRef"] = {
        "name": "bedrockgateway-secrets", "key": "apigw-provenance-secret", "optional": True}
    with pytest.raises(ValueError, match="rollout is incomplete"):
        rollout.verify_readiness(*snapshot)


@pytest.mark.parametrize("case", [
    "deploy_uid", "deploy_generation", "template", "unobserved", "replica_failure", "revision", "rs_owner",
    "rs_controller", "rs_template", "rs_revision", "rs_deleting", "rs_missing", "rs_duplicate", "rs_namespace",
    "pod_owner", "pod_controller", "pod_deleting", "pod_not_ready", "pod_pending", "pod_namespace", "pod_missing",
    "pod_extra", "pod_image", "secret_name", "secret_key", "secret_optional", "secret_duplicate", "trust_false",
    "annotation", "injected_init",
])
def test_rejects_unproven_current_pod(snapshot, case):
    d, rs, pod = snapshot[1], snapshot[2]["items"][0], snapshot[3]["items"][0]
    env = pod["spec"]["containers"][0]["env"]
    if case == "deploy_uid": d["metadata"]["uid"] = "replacement"
    elif case == "deploy_generation": d["metadata"]["generation"] = 3
    elif case == "template": d["spec"]["template"]["metadata"]["labels"]["changed"] = "true"
    elif case == "unobserved": d["status"]["observedGeneration"] = 1
    elif case == "replica_failure": d["status"]["conditions"] = [{"type": "ReplicaFailure", "status": "True"}]
    elif case == "revision": d["metadata"]["annotations"].pop("deployment.kubernetes.io/revision")
    elif case == "rs_owner": rs["metadata"]["ownerReferences"][0]["uid"] = "replacement"
    elif case == "rs_controller": rs["metadata"]["ownerReferences"][0]["controller"] = False
    elif case == "rs_template": rs["spec"]["template"]["metadata"]["annotations"]["another"] = "revision"
    elif case == "rs_revision": rs["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = "1"
    elif case == "rs_deleting": rs["metadata"]["deletionTimestamp"] = "now"
    elif case == "rs_namespace": rs["metadata"]["namespace"] = "other"
    elif case == "rs_missing": snapshot[2]["items"] = []
    elif case == "rs_duplicate": snapshot[2]["items"].append(copy.deepcopy(rs))
    elif case == "pod_owner": pod["metadata"]["ownerReferences"][0]["uid"] = "old-rs"
    elif case == "pod_controller": pod["metadata"]["ownerReferences"][0]["controller"] = False
    elif case == "pod_deleting": pod["metadata"]["deletionTimestamp"] = "now"
    elif case == "pod_not_ready": pod["status"]["conditions"][0]["status"] = "False"
    elif case == "pod_pending": pod["status"]["phase"] = "Pending"
    elif case == "pod_namespace": pod["metadata"]["namespace"] = "other"
    elif case == "pod_missing": snapshot[3]["items"] = []
    elif case == "pod_extra": snapshot[3]["items"].append(copy.deepcopy(pod))
    elif case == "pod_image": pod["spec"]["containers"][0]["image"] = "gateway@sha256:" + "b" * 64
    elif case == "secret_name": env[0]["valueFrom"]["secretKeyRef"]["name"] = "bedrockgateway-secrets"
    elif case == "secret_key": env[0]["valueFrom"]["secretKeyRef"]["key"] = "other-key"
    elif case == "secret_optional": env[0]["valueFrom"]["secretKeyRef"]["optional"] = True
    elif case == "secret_duplicate": env.append(copy.deepcopy(env[0]))
    elif case == "trust_false": env[1]["value"] = "false"
    elif case == "annotation": pod["metadata"]["annotations"]["instrumentation.opentelemetry.io/inject-java"] = "true"
    elif case == "injected_init": pod["spec"]["initContainers"] = [{"name": "opentelemetry-auto-instrumentation-java"}]
    with pytest.raises(ValueError):
        rollout.verify_readiness(*snapshot)


def normalized_snapshot(snapshot, mode="both_absent"):
    """Real admission shape: workload false survives; template/Pod keys vanish."""
    keys = list(rollout.INSTRUMENTATION_OPT_OUT)
    templates = [snapshot[0]["spec"]["template"], snapshot[1]["spec"]["template"],
                 snapshot[2]["items"][0]["spec"]["template"]]
    if mode != "pod_absent":
        for template in templates:
            for key in keys[::2] if mode == "mixed" else keys:
                template["metadata"]["annotations"].pop(key)
    if mode != "template_absent":
        for key in keys[1::2] if mode == "mixed" else keys:
            snapshot[3]["items"][0]["metadata"]["annotations"].pop(key)
    return snapshot


@pytest.mark.parametrize("mode", ["both_absent", "mixed", "pod_absent", "template_absent"])
def test_accepts_actual_admission_normalization_with_workload_opt_out(snapshot, mode):
    normalized_snapshot(snapshot, mode)
    # Standard EKS IRSA injection is independent of language instrumentation and
    # does not change the gateway's reviewed env entries or its trust reference.
    snapshot[3]["items"][0]["spec"]["containers"][0]["env"].extend([
        {"name": "AWS_DEFAULT_REGION", "value": "us-east-1"},
        {"name": "AWS_REGION", "value": "us-east-1"},
        {"name": "AWS_ROLE_ARN", "value": "arn:aws:iam::123456789012:role/gateway"},
        {"name": "AWS_STS_REGIONAL_ENDPOINTS", "value": "regional"},
        {"name": "AWS_WEB_IDENTITY_TOKEN_FILE", "value": "/var/run/secrets/eks.amazonaws.com/serviceaccount/token"},
    ])
    assert rollout.verify_readiness(*snapshot)["status"] == "current_pod_trust_ready"


@pytest.mark.parametrize("scope", ["workload", "template", "pod"])
@pytest.mark.parametrize("value", ["true", "named-instrumentation", "False", "", True, False, None, 0, [], {}])
def test_normalization_never_accepts_enabled_or_malformed_annotation(snapshot, scope, value):
    normalized_snapshot(snapshot)
    key = "instrumentation.opentelemetry.io/inject-java"
    if scope == "workload":
        snapshot[1]["metadata"]["annotations"][key] = value
    elif scope == "pod":
        snapshot[3]["items"][0]["metadata"]["annotations"][key] = value
    else:
        # Hold template equality/current RS constant to exercise the annotation
        # predicate itself rather than a different proof refusing this snapshot.
        for template in [snapshot[0]["spec"]["template"], snapshot[1]["spec"]["template"],
                         snapshot[2]["items"][0]["spec"]["template"]]:
            template["metadata"]["annotations"][key] = value
    with pytest.raises(ValueError, match="instrumentation opt-out"):
        rollout.verify_readiness(*snapshot)


@pytest.mark.parametrize("key", list(rollout.INSTRUMENTATION_OPT_OUT))
def test_normalization_still_requires_every_explicit_workload_opt_out(snapshot, key):
    normalized_snapshot(snapshot)
    snapshot[1]["metadata"]["annotations"].pop(key)
    with pytest.raises(ValueError, match="workload instrumentation opt-out"):
        rollout.verify_readiness(*snapshot)


def test_normalized_annotations_never_hide_an_injected_initcontainer(snapshot):
    normalized_snapshot(snapshot)
    snapshot[3]["items"][0]["spec"]["initContainers"] = [{"name": "opentelemetry-auto-instrumentation-java"}]
    with pytest.raises(ValueError, match="auto-injected instrumentation"):
        rollout.verify_readiness(*snapshot)
