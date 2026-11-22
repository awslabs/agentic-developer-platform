"""Activation owns only its flags; server defaults and external fields survive."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from installation import activation_write as write
from installation.config import LABEL, Refusal


@pytest.fixture
def runtime():
    metadata = {"namespace": "superplane", "labels": {LABEL: "owner"}}
    api = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {**copy.deepcopy(metadata), "name": "superplane-api"},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "superplane-api",
                            "image": "repo@sha256:original",
                            "env": [
                                {"name": "SUPERPLANE_MANAGEMENT_ONLY", "value": "true"},
                                {"name": "PRESERVE", "value": "setting"},
                                {
                                    "name": "SUPERPLANE_OPERATION_DISPATCH_ENABLED",
                                    "value": "false",
                                },
                            ],
                        }
                    ]
                }
            }
        },
    }
    worker = {
        "apiVersion": "keda.sh/v1alpha1",
        "kind": "ScaledJob",
        "metadata": {
            **copy.deepcopy(metadata),
            "name": "superplane-paid-worker",
            "annotations": {
                "autoscaling.keda.sh/paused": "true",
                "adp.aws-e.io/preparation-only": "prepared",
            },
        },
        "spec": {"maxReplicaCount": 1},
    }
    network = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            **copy.deepcopy(metadata),
            "name": "superplane-paid-worker-preparation-deny",
        },
        "spec": {"policyTypes": ["Egress"], "egress": []},
    }
    before = [api, worker, network]
    after = copy.deepcopy(before)
    after[0]["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = "false"
    after[0]["spec"]["template"]["spec"]["containers"][0]["env"][2]["value"] = "true"
    after[1]["metadata"]["annotations"] = {"autoscaling.keda.sh/paused": "false"}
    after[2]["spec"]["egress"] = [{"ports": [{"protocol": "TCP", "port": 443}]}]
    state = {write.identity(d): copy.deepcopy(d) for d in before}
    for n, d in enumerate(state.values()):
        d["metadata"].update(uid=str(n), resourceVersion="1")
        d["metadata"]["annotations"] = {
            **d["metadata"].get("annotations", {}),
            "external": "preserved",
        }
    state[write.identity(network)]["spec"].pop("egress")
    calls = []

    def kube(*args):
        key = next(k for k in state if k[0] == args[1] and k[2] == args[2])
        candidate = copy.deepcopy(state[key])
        patch = json.loads(args[-1])
        for op in patch:
            parent, name = write.parent(candidate, op["path"])
            if op["op"] == "test":
                assert parent[name] == op["value"]
            elif op["op"] == "remove":
                del parent[name]
            else:
                assert op["op"] == "add" or name in parent
                parent[name] = op["value"]
        candidate["metadata"]["resourceVersion"] = str(
            int(candidate["metadata"]["resourceVersion"]) + 1
        )
        state[key] = candidate
        calls.append(patch)

    installer = SimpleNamespace(
        owner="owner",
        receipt={"remote_lock": True},
        existing=lambda d: copy.deepcopy(state[write.identity(d)]),
        kube=kube,
        save=Mock(),
    )
    return installer, before, after, state, calls


def test_activation_and_rollback_preserve_unowned_fields_and_omitted_empty_policy(
    runtime,
):
    i, before, after, state, calls = runtime
    write.apply(i, before, after)
    assert len(calls) == 3
    assert any(op["op"] == "add" and op["path"] == "/spec/egress" for op in calls[-1])
    assert all(
        d["metadata"]["annotations"]["external"] == "preserved" for d in state.values()
    )
    write.apply(i, before, after)
    assert len(calls) == 3
    write.apply(i, after, before)
    assert len(calls) == 6
    assert all(
        entry["state"] == "verified" for entry in i.receipt["native_activation_writes"]
    )
    assert all(
        op["path"] != "/spec/template/spec/containers/0/env"
        for patch in calls
        for op in patch
    )


@pytest.mark.parametrize(
    "drift", ["owner", "image", "extra-env", "deleting", "uid", "resourceVersion"]
)
def test_live_identity_or_configuration_drift_refuses_before_write(runtime, drift):
    i, before, after, state, calls = runtime
    live = state[write.identity(before[0])]
    if drift == "owner":
        live["metadata"]["labels"][LABEL] = "other"
    elif drift == "image":
        live["spec"]["template"]["spec"]["containers"][0]["image"] = "other"
    elif drift == "extra-env":
        live["spec"]["template"]["spec"]["containers"][0]["env"].append(
            {"name": "UNKNOWN", "value": "1"}
        )
    elif drift == "deleting":
        live["metadata"]["deletionTimestamp"] = "now"
    else:
        live["metadata"].pop(drift)
    with pytest.raises(Refusal):
        write.apply(i, before, after)
    assert not calls


def test_changed_desired_image_and_missing_lock_refuse(runtime):
    i, before, after, state, calls = runtime
    after[0]["spec"]["template"]["spec"]["containers"][0]["image"] = "other"
    with pytest.raises(Refusal, match="unreviewed configuration"):
        write.apply(i, before, after)
    i.receipt["remote_lock"] = False
    with pytest.raises(Refusal, match="installer lock"):
        write.apply(i, before, before)
    assert not calls


def test_existing_promotion_fence_can_refuse_activation(runtime, monkeypatch):
    from installation.release_fence import ReleaseFence

    i, before, after, state, calls = runtime
    i.receipt["promotion"] = {"selected": "release"}
    i.env = {"environment": "dev"}

    def refuse(_):
        raise Refusal("release changed")

    monkeypatch.setattr(ReleaseFence, "guard", refuse)
    with pytest.raises(Refusal, match="release changed"):
        write.apply(i, before, after)
    assert not calls


def test_api_server_defaults_survive_without_false_configuration_drift(runtime):
    i, before, after, state, calls = runtime
    container = state[write.identity(before[0])]["spec"]["template"]["spec"][
        "containers"
    ][0]
    container.update(
        terminationMessagePath="/dev/termination-log",
        terminationMessagePolicy="File",
        imagePullPolicy="IfNotPresent",
    )
    write.apply(i, before, after)
    observed = state[write.identity(before[0])]["spec"]["template"]["spec"][
        "containers"
    ][0]
    assert observed["terminationMessagePath"] == "/dev/termination-log"
    assert observed["imagePullPolicy"] == "IfNotPresent"


def test_nondefault_container_setting_is_not_hidden(runtime):
    i, before, after, state, calls = runtime
    container = state[write.identity(before[0])]["spec"]["template"]["spec"][
        "containers"
    ][0]
    container["imagePullPolicy"] = "Never"
    with pytest.raises(Refusal, match="reviewed states"):
        write.apply(i, before, after)
    assert not calls
