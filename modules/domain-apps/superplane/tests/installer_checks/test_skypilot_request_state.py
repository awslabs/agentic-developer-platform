import copy
import json
from types import SimpleNamespace

import pytest

from installation.config import Refusal, validate
from installation.manifests import render
from installation.skypilot_state import preflight


def selected(environment):
    environment["skypilot_request_state"] = {
        "claim": "retained-skypilot-requests",
        "uid": "12345678-1234-1234-1234-1234567890ab",
    }
    return environment["skypilot_request_state"]


def test_retained_volume_is_referenced_but_never_owned(environment, release):
    state = selected(environment)
    validate(environment, release)
    documents = render(environment, release)
    assert not any(
        document["kind"] in {"PersistentVolume", "PersistentVolumeClaim"}
        for document in documents
    )
    deployment = next(
        document
        for document in documents
        if document["kind"] == "Deployment"
        and document["metadata"]["name"] == "skypilot-api"
    )
    assert deployment["spec"]["replicas"] == 1
    assert deployment["spec"]["strategy"] == {"type": "Recreate"}
    pod = deployment["spec"]["template"]["spec"]
    assert next(
        volume for volume in pod["volumes"] if volume["name"] == "sky-state"
    ) == {"name": "sky-state", "persistentVolumeClaim": {"claimName": state["claim"]}}
    backend = pod["containers"][0]
    assert {entry["name"]: entry.get("value") for entry in backend["env"]}[
        "ADP_SKYPILOT_STATE_CLAIM"
    ] == state["uid"]
    assert any(
        mount["name"] == "sky-state" and mount["mountPath"] == "/home/sky"
        for mount in backend["volumeMounts"]
    )


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "",
        "replaced",
        {"claim": "retained", "uid": "not-a-uid"},
        {"claim": "../escape", "uid": "12345678-1234-1234-1234-1234567890ab"},
    ],
)
def test_invalid_request_volume_binding_is_refused(environment, release, invalid):
    environment["skypilot_request_state"] = invalid
    if invalid is None:
        validate(environment, release)
    else:
        with pytest.raises(Refusal):
            validate(environment, release)


@pytest.mark.parametrize("change", [None, "uid", "terminating", "unbound", "shared"])
def test_preflight_checks_exact_bound_single_writer_claim(environment, change):
    state = selected(environment)
    claim = {
        "metadata": {
            "name": state["claim"],
            "namespace": environment["skypilot_namespace"],
            "uid": state["uid"],
        },
        "spec": {"volumeName": "retained-volume", "accessModes": ["ReadWriteOnce"]},
        "status": {"phase": "Bound"},
    }
    original = copy.deepcopy(claim)
    if change == "uid":
        claim["metadata"]["uid"] = "replaced"
    elif change == "terminating":
        claim["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    elif change == "unbound":
        claim["status"]["phase"] = "Pending"
    elif change == "shared":
        claim["spec"]["accessModes"] = ["ReadWriteMany"]
    commands = []

    def kube(*arguments):
        commands.append(arguments)
        return json.dumps(claim)

    installer = SimpleNamespace(env=environment, kube=kube, json=json.loads)
    if change is None:
        assert preflight(installer)["retention"] == "external-owner"
        assert claim == original
    else:
        with pytest.raises(Refusal):
            preflight(installer)
    assert commands == [
        (
            "get",
            "persistentvolumeclaim",
            state["claim"],
            "-n",
            environment["skypilot_namespace"],
            "-o",
            "json",
        )
    ]
