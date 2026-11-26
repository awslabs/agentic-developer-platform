"""An existing paused installation gains credentials without rewriting its worker."""

from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from installation import management_maintenance as setup
from installation import runtime_maintenance as runtime
from installation.config import Refusal, digest
from installation.manifests import render
from installation.lifecycle_worker import expected_binding
from installation import paid_worker

from .test_management_workspace import configured
from .test_runtime_maintenance import maintenance, native, retained  # noqa: F401

__all__ = ["maintenance", "native", "retained"]


@pytest.fixture
def selected(retained, monkeypatch):
    installer, server, before = retained
    env, lock, authority, *_ = configured(installer.env, installer.lock)
    for name in (
        "credential_controller",
        "management_workspace",
        "api_producer_role",
        "direct_execution",
    ):
        installer.env[name] = env[name]
    installer.lock = lock
    installer.release = digest(lock)
    installer.env["api_adapters"]["dispatcher"]["role_arn"] = env[
        "management_workspace"
    ]["bootstrap_role_arn"]
    before[2]["data"]["binding.json"] = json.dumps(
        expected_binding(installer.env, lock), indent=2
    )
    docs = [{"metadata": {"labels": {"adp.aws-e.io/installation": installer.owner}}}]
    paid_worker.project(installer.env, lock, docs)
    before[3]["data"].update(
        next(
            d["data"]
            for d in docs
            if d.get("kind") == "ConfigMap"
            and d["metadata"]["name"] == "superplane-paid-worker-config"
        )
    )
    server.values = {
        t: deepcopy(v) for t, v in zip(runtime.TARGETS, before, strict=True)
    }
    installer.receipt["management_api_server"] = authority["management_target"][
        "endpoint"
    ]
    store, writes = {}, []
    store[("ServiceAccount", installer.env["namespace"], "superplane-api")] = {
        "kind": "ServiceAccount",
        "metadata": {
            "name": "superplane-api",
            "namespace": installer.env["namespace"],
            "annotations": {
                "eks.amazonaws.com/role-arn": env["management_workspace"][
                    "bootstrap_role_arn"
                ]
            },
        },
    }
    installer.existing = lambda doc: deepcopy(store.get(setup.key(doc)))
    original_kube = installer.kube

    def kube(*args, **kwargs):
        if args[0] == "get" and args[-1] == "jsonpath={.metadata.uid}":
            p = authority["projection"]
            ids = {
                p["namespace"]: p["namespace_uid"],
                p["reader_secret"]: p["reader_secret_uid"],
                p["mutator_secret"]: p["mutator_secret_uid"],
            }
            return SimpleNamespace(stdout=ids[args[2]])
        return original_kube(*args, **kwargs)

    installer.kube = kube

    def create(docs):
        assert server.lock
        for doc in docs:
            assert setup.key(doc) not in store
            assert doc["kind"] != "Secret"
            saved = deepcopy(doc)
            saved["metadata"].update(
                uid="created-" + str(len(store)), resourceVersion="1"
            )
            store[setup.key(doc)] = saved
            writes.append(setup.key(doc))

    installer.apply = create
    installer.wait_job = lambda job: writes.append(
        ("wait", None, job["metadata"]["name"])
    )
    original_pods = runtime.api_pods

    def pods(i, deployment):
        if deployment["metadata"]["name"] != setup.NAME:
            return original_pods(i, deployment)
        ref = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
        return [
            {
                "metadata": {"uid": "controller-pod"},
                "status": {
                    "containerStatuses": [
                        {"name": setup.NAME, "ready": True, "imageID": ref}
                    ]
                },
            }
        ]

    monkeypatch.setattr(runtime, "api_pods", pods)
    return installer, server, before, store, writes


def test_saved_setup_orders_registration_before_controller_and_retains_worker(selected):
    installer, server, before, store, writes = selected
    value = runtime.plan(installer, before, retain_worker=True, management_setup=True)
    assert value["after"][1:] == value["before"][1:]
    assert (
        value["after"][0]["spec"]["template"]["spec"]["containers"][1:]
        == value["before"][0]["spec"]["template"]["spec"]["containers"][1:]
    )
    assert all(
        d["kind"] not in {"Secret", "ScaledJob"}
        for d in value["management_setup"]["documents"]
    )
    runtime.apply(installer, value, digest(value))
    wait = next(i for i, item in enumerate(writes) if item[0] == "wait")
    controller = next(i for i, item in enumerate(writes) if item[0] == "Deployment")
    assert wait < controller
    assert server.values[runtime.TARGETS[1]] == before[1]
    assert not server.lock
    original = list(writes)
    runtime.apply(installer, value, digest(value))
    assert [x for x in writes[len(original) :] if x[0] != "wait"] == []


def test_existing_exact_foundation_is_not_rewritten_and_replacement_refuses(selected):
    installer, server, before, store, writes = selected
    pod = deepcopy(before[0]["spec"]["template"]["spec"])
    foundation = next(
        d for d in setup.documents(installer, pod) if d["kind"] == "ClusterRole"
    )
    foundation["metadata"].update(uid="original-issuer-role", resourceVersion="3")
    store[setup.key(foundation)] = foundation
    value = runtime.plan(installer, before, retain_worker=True, management_setup=True)
    runtime.apply(installer, value, digest(value))
    assert setup.key(foundation) not in writes
    store[setup.key(foundation)]["metadata"]["uid"] = "foreign-replacement"
    with pytest.raises(Refusal, match="foundation changed"):
        setup.observe(installer, value["management_setup"])


def test_failed_registration_retains_lock_and_does_not_roll_out_api(selected):
    installer, server, before, store, writes = selected
    value = runtime.plan(installer, before, retain_worker=True, management_setup=True)

    def fail(job):
        raise Refusal("Registration failed")

    installer.wait_job = fail
    with pytest.raises(Refusal, match="Registration failed"):
        runtime.apply(installer, value, digest(value))
    assert server.lock and not server.patches
    assert not any(k[0] == "Deployment" for k in store)


@pytest.mark.parametrize("fault", ["worker", "transport", "deadline"])
def test_setup_refuses_unrelated_runtime_changes(selected, fault):
    installer, _, before, _, _ = selected
    kwargs = {"retain_worker": True, "management_setup": True}
    kwargs.update(
        {
            "worker": {"retain_worker": False},
            "transport": {"transport_mode": "matched-api"},
            "deadline": {"worker_active_deadline_seconds": 10800},
        }[fault]
    )
    with pytest.raises(Refusal, match="retains"):
        runtime.plan(installer, before, **kwargs)


def test_changed_projection_secret_refuses_before_writes(selected):
    installer, server, before, _, writes = selected
    original = installer.kube

    def kube(*args, **kwargs):
        if args[-1] == "jsonpath={.metadata.uid}":
            return SimpleNamespace(stdout="replacement-secret")
        return original(*args, **kwargs)

    installer.kube = kube
    with pytest.raises(Refusal, match="projection identity"):
        runtime.plan(installer, before, retain_worker=True, management_setup=True)
    assert not writes and not server.lock


def test_dedicated_profiles_must_survive_additive_setup(selected):
    installer, _, before, store, _ = selected
    docs = render(installer.env, installer.lock)
    cm = next(
        d
        for d in docs
        if d["kind"] == "ConfigMap" and "profiles.json" in d.get("data", {})
    )
    store[setup.key(cm)] = cm
    before[0]["spec"]["template"]["spec"]["volumes"].append(
        {"name": "controller-profiles", "configMap": {"name": cm["metadata"]["name"]}}
    )
    setup.preserve_profiles(installer, before[0])
    installer.env["controller_profiles"]["tenants"] = {}
    with pytest.raises(Refusal, match="workspace profile"):
        setup.preserve_profiles(installer, before[0])


def test_saved_setup_recomputes_real_renderer_and_rejects_changed_document(selected):
    installer, server, before, _, writes = selected
    value = runtime.plan(installer, before, retain_worker=True, management_setup=True)
    changed = deepcopy(value)
    role = next(
        d
        for d in changed["management_setup"]["documents"]
        if d["kind"] == "ClusterRole"
    )
    role["rules"][0]["verbs"].append("create")
    with pytest.raises(Refusal, match="plan differs"):
        runtime.reviewed(installer, changed, digest(changed))
    assert not writes and not server.lock


def test_concurrent_same_named_foundation_cannot_be_adopted(selected):
    installer, server, before, store, writes = selected
    value = runtime.plan(installer, before, retain_worker=True, management_setup=True)
    foreign = deepcopy(value["management_setup"]["documents"][0])
    foreign["metadata"].update(uid="concurrent-owner", resourceVersion="1")
    store[setup.key(foreign)] = foreign
    with pytest.raises(Refusal, match="Unconfirmed management create"):
        runtime.apply(installer, value, digest(value))
    assert not writes and not server.patches


def test_actual_api_role_must_match_before_registration(selected):
    installer, server, before, store, writes = selected
    store[("ServiceAccount", installer.env["namespace"], "superplane-api")]["metadata"][
        "annotations"
    ]["eks.amazonaws.com/role-arn"] = "foreign-role"
    with pytest.raises(Refusal, match="API role differs"):
        runtime.plan(installer, before, retain_worker=True, management_setup=True)
    assert not writes and not server.lock
