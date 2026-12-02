"""Only one new workspace policy and three reviewed runtime references change."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid5

import pytest

from installation import lifecycle_foundations, workspace_policy_extension as extension
from installation.config import Refusal, digest
from installation.manifests import render
from .test_lifecycle_foundations import setup
from .test_paid_worker import native

__all__ = ["native", "setup"]
REQUEST = "d1502703-c910-4688-8b0c-662061583b22"
WORKSPACE = str(
    uuid5(
        UUID("0831ad7c-9dba-5dc3-b75d-eabf596c9975"),
        "10000000-0000-0000-0000-000000000001/" + REQUEST,
    )
)
OLD_WORKSPACE = "20000000-0000-0000-0000-000000000002"


@pytest.fixture
def prepared(setup):
    env, lock = setup
    old = json.loads(env["lifecycle_foundations"]["policy_json"])
    old["workspace_policies"] = {
        env["org_id"]: {OLD_WORKSPACE: copy.deepcopy(old["tenants"][env["org_id"]])}
    }
    raw = json.dumps(old)
    env["lifecycle_foundations"]["policy_json"] = raw
    env["paid_worker"]["lifecycle_policy_sha256"] = extension.sha(raw)
    docs = render(env, lock) + lifecycle_foundations.documents(env)
    objects = {(doc["kind"], doc["metadata"]["name"]): doc for doc in docs}
    before = {
        key: copy.deepcopy(objects[kind, name])
        for key, kind, name in (
            ("api", "Deployment", "superplane-api"),
            ("worker", "ScaledJob", "superplane-paid-worker"),
            ("binding", "ConfigMap", "superplane-paid-worker-binding"),
            ("worker_config", "ConfigMap", "superplane-paid-worker-config"),
            ("policy", "ConfigMap", env["paid_worker"]["lifecycle_policy_configmap"]),
            (
                "state",
                "PersistentVolumeClaim",
                env["paid_worker"]["lifecycle_state_claim"],
            ),
        )
    }
    for key, doc in before.items():
        doc["metadata"].update(uid="uid-" + key, resourceVersion="10")
    candidate = copy.deepcopy(old)
    candidate["workspace_policies"][env["org_id"]][WORKSPACE] = copy.deepcopy(
        old["tenants"][env["org_id"]]
    )
    candidate["workspace_policies"][env["org_id"]][WORKSPACE]["workspace_defaults"] = {
        "example": "new-only"
    }
    arguments = {
        "request_id": REQUEST,
        "workspace_id": WORKSPACE,
        "policy_json": json.dumps(candidate),
        "configmap_name": "superplane-lifecycle-policy-f74c2f7b",
    }
    return SimpleNamespace(
        env=env, lock=lock, before=before, candidate=candidate, arguments=arguments
    )


def make(f):
    return extension.plan(f.env, f.lock, f.before, **f.arguments)


def test_plan_preserves_old_policies_runtime_fields_and_pvc(prepared):
    f = prepared
    worker_pod = extension.pod_spec(f.before["worker"])
    worker_pod["hostAliases"] = [{"ip": "192.0.2.1", "hostnames": ["fixture.invalid"]}]
    worker_pod["containers"][0]["resources"] = {"limits": {"cpu": "100m"}}
    original = copy.deepcopy((f.env, f.lock, f.before, f.arguments))
    value = make(f)
    assert (f.env, f.lock, f.before, f.arguments) == original
    assert value["before"]["policy"] == value["after"]["policy"]
    assert value["before"]["state"] == value["after"]["state"]
    assert value["new_configmap"]["immutable"] is True
    assert (
        value["new_configmap"]["metadata"]["name"]
        != f.before["policy"]["metadata"]["name"]
    )
    changes = extension.replacements(value["before"], value["after"])
    replaced = [row["path"] for row in changes if row["op"] == "replace"]
    assert len(replaced) == 3
    assert sum(path.endswith("/configMap/name") for path in replaced) == 2
    assert any(
        path.endswith("/adp.aws-e.io~1lifecycle-policy-sha256") for path in replaced
    )
    restored = copy.deepcopy(f.candidate)
    restored["workspace_policies"][f.env["org_id"]].pop(WORKSPACE)
    assert restored == json.loads(f.env["lifecycle_foundations"]["policy_json"])


@pytest.mark.parametrize(
    "fault",
    [
        "tenant",
        "old-workspace",
        "second-workspace",
        "remove-old",
        "schema",
        "management",
    ],
)
def test_policy_extension_cannot_change_existing_scope_or_skip_validation(
    prepared, fault
):
    f = prepared
    org = f.env["org_id"]
    candidate = f.candidate
    if fault == "tenant":
        candidate["tenants"][org]["workspace_defaults"] = {"changed": True}
    elif fault == "old-workspace":
        candidate["workspace_policies"][org][OLD_WORKSPACE]["workspace_defaults"] = {
            "changed": True
        }
    elif fault == "second-workspace":
        candidate["workspace_policies"][org][REQUEST] = candidate["workspace_policies"][
            org
        ][WORKSPACE]
    elif fault == "remove-old":
        candidate["workspace_policies"][org].pop(OLD_WORKSPACE)
    elif fault == "schema":
        candidate["workspace_policies"][org][WORKSPACE]["unreviewed"] = True
    else:
        candidate["workspace_policies"][org][WORKSPACE]["management_account_id"] = (
            "999999999999"
        )
    f.arguments["policy_json"] = json.dumps(candidate)
    with pytest.raises((Refusal, ValueError)):
        make(f)


@pytest.mark.parametrize(
    "fault",
    [
        "dispatch",
        "launcher",
        "image",
        "claim",
        "subpath",
        "mutable",
        "old-name",
        "owner",
    ],
)
def test_runtime_preconditions_cannot_be_relaxed(prepared, fault):
    f = prepared
    api = extension.pod_spec(f.before["api"])
    worker = extension.pod_spec(f.before["worker"])
    if fault == "dispatch":
        extension.variable(
            extension.container(api, "superplane-api"),
            "SUPERPLANE_OPERATION_DISPATCH_ENABLED",
        )["value"] = "true"
    elif fault == "launcher":
        f.before["worker"]["metadata"]["annotations"]["autoscaling.keda.sh/paused"] = (
            "false"
        )
    elif fault == "image":
        worker["containers"][0]["image"] = "unreviewed:latest"
    elif fault == "claim":
        extension.one(worker["volumes"], "state")["persistentVolumeClaim"][
            "claimName"
        ] = "foreign-state"
    elif fault == "subpath":
        extension.one(worker["containers"][0]["volumeMounts"], "policy")["subPath"] = (
            "old.json"
        )
    elif fault == "mutable":
        f.before["policy"]["immutable"] = False
    elif fault == "old-name":
        f.arguments["configmap_name"] = f.before["policy"]["metadata"]["name"]
    else:
        f.before["api"]["metadata"]["labels"].clear()
    with pytest.raises(Refusal):
        make(f)


def consumer(kind, *, phase=None, active=False, authority=False, policy=True):
    pod = {
        "serviceAccountName": "superplane-paid-worker"
        if authority
        else "credential-free"
    }
    if policy:
        pod["volumes"] = [{"name": "policy", "configMap": {"name": "old-policy"}}]
    row = {
        "kind": kind,
        "metadata": {"uid": "historical-" + kind},
        "spec": pod if kind == "Pod" else {"template": {"spec": pod}},
    }
    if phase:
        row["status"] = {
            "phase": phase,
            "conditions": [{"type": "Complete", "status": "True"}],
        }
    if active:
        row["status"] = {"active": 1}
    return row


def test_consumer_census_preserves_history_and_credential_free_diagnostics(prepared):
    f = prepared
    rows = [
        consumer("Pod", phase="Failed", authority=True),
        consumer("Job", phase="Succeeded", authority=True),
        consumer("Job", active=True, policy=False),
    ]
    history = extension.consumers(
        rows, f.before["api"], f.before["worker"], ["old-policy"]
    )
    assert len(history) == 2
    assert rows[0]["spec"]["volumes"][0]["configMap"]["name"] == "old-policy"


@pytest.mark.parametrize(
    "row",
    [
        consumer("Pod", phase="Running", authority=True, policy=False),
        consumer("Job", active=True, authority=True, policy=False),
        consumer("Deployment"),
    ],
)
def test_live_authority_or_unknown_policy_consumer_prevents_switch(prepared, row):
    with pytest.raises(Refusal):
        extension.consumers(
            [row], prepared.before["api"], prepared.before["worker"], ["old-policy"]
        )


def test_lost_or_replaced_installation_lock_prevents_writes(prepared):
    value = make(prepared)
    installer = SimpleNamespace(
        env=prepared.env,
        lock=prepared.lock,
        receipt={"remote_lock": {"etag": "original"}},
        reconcile_lock_attempt=Mock(return_value={"etag": "replaced"}),
        kube=Mock(),
    )
    with pytest.raises(Refusal, match="lock"):
        extension.apply_locked(installer, value, digest(value))
    installer.kube.assert_not_called()


def test_tampered_plan_cannot_add_a_runtime_mutation(prepared):
    value = make(prepared)
    value["after"]["worker"]["spec"]["maxReplicaCount"] = 99
    installer = SimpleNamespace(env=prepared.env, lock=prepared.lock, kube=Mock())
    with pytest.raises(Refusal, match="plan changed"):
        extension.apply_locked(installer, value, digest(value))
    installer.kube.assert_not_called()


def operator(f, monkeypatch, *, lose_response=None, replace_after_worker=False):
    current = copy.deepcopy(f.before)
    created, writes = {}, []
    lost = False
    lock = {"etag": "original-lock"}
    installer = SimpleNamespace(
        env=f.env,
        lock=f.lock,
        receipt={"remote_lock": lock},
        save=Mock(),
        reconcile_lock_attempt=Mock(return_value=lock),
    )

    def existing(doc):
        return copy.deepcopy(created.get(doc["metadata"]["name"]))

    def kube(*args, data=None):
        nonlocal lost
        if args[0] == "get":
            assert args[1] == extension.CENSUS
            return SimpleNamespace(
                stdout=json.dumps(
                    {"items": [current["api"], current["worker"], *installer.census]}
                )
            )
        if args[0] == "create":
            doc = json.loads(data)
            name = doc["metadata"]["name"]
            assert name not in created
            doc["metadata"].update(uid="new-map-uid", resourceVersion="11")
            created[name] = doc
            action = "create"
        else:
            assert args[0] == "patch"
            key = "worker" if args[1] == "ScaledJob" else "api"
            assert args[2] == current[key]["metadata"]["name"]
            assert "--patch-file=/dev/stdin" in args
            patch = json.loads(data)
            for row in patch:
                parts = [
                    part.replace("~1", "/").replace("~0", "~")
                    for part in row["path"].split("/")[1:]
                ]
                parent = current[key]
                for part in parts[:-1]:
                    parent = (
                        parent[int(part)] if isinstance(parent, list) else parent[part]
                    )
                leaf = int(parts[-1]) if isinstance(parent, list) else parts[-1]
                if row["op"] == "test":
                    assert parent[leaf] == row["value"]
                else:
                    assert row["op"] == "replace"
                    parent[leaf] = row["value"]
            current[key]["metadata"]["resourceVersion"] = "12"
            action = key
            if key == "worker" and replace_after_worker:
                next(iter(created.values()))["metadata"]["uid"] = "foreign-replacement"
        writes.append(action)
        if action == lose_response and not lost:
            lost = True
            raise RuntimeError("response lost after durable write")

    installer.existing, installer.kube = existing, kube
    installer.json = lambda value: json.loads(value.stdout)
    installer.census = []
    monkeypatch.setattr(extension, "snapshots", lambda _: copy.deepcopy(current))
    monkeypatch.setattr(extension, "quiescent", Mock(return_value=[]))
    return installer, current, created, writes


def test_owner_switch_is_idempotent_and_preserves_previous_configmap(
    prepared, monkeypatch
):
    value = make(prepared)
    installer, current, _, writes = operator(prepared, monkeypatch)
    result = extension.apply_locked(installer, value, digest(value))
    assert result["state"] == "observed-paused"
    assert writes == ["create", "worker", "api"]
    assert current["policy"] == prepared.before["policy"]
    assert current["state"] == prepared.before["state"]
    extension.apply_locked(installer, value, digest(value))
    assert writes == ["create", "worker", "api"]
    assert installer.reconcile_lock_attempt.call_count > len(writes)


@pytest.mark.parametrize("lost", ["create", "worker", "api"])
def test_lost_write_response_resumes_from_exact_durable_state(
    prepared, monkeypatch, lost
):
    value = make(prepared)
    installer, _, _, writes = operator(prepared, monkeypatch, lose_response=lost)
    with pytest.raises(RuntimeError, match="response lost"):
        extension.apply_locked(installer, value, digest(value))
    extension.apply_locked(installer, value, digest(value))
    assert writes == ["create", "worker", "api"]
    assert installer.receipt[extension.KEY]["worker"]["state"] == "observed"
    assert installer.receipt[extension.KEY]["api"]["state"] == "observed"


def test_new_configmap_replacement_stops_before_api_switch(prepared, monkeypatch):
    value = make(prepared)
    installer, _, _, writes = operator(prepared, monkeypatch, replace_after_worker=True)
    with pytest.raises(Refusal, match="UID changed"):
        extension.apply_locked(installer, value, digest(value))
    assert writes == ["create", "worker"]


def test_original_policy_replacement_prevents_any_write(prepared, monkeypatch):
    value = make(prepared)
    installer, current, _, writes = operator(prepared, monkeypatch)
    current["policy"]["metadata"]["uid"] = "replacement"
    with pytest.raises(Refusal, match="projection changed"):
        extension.apply_locked(installer, value, digest(value))
    assert not writes


def target_arguments(f):
    candidate = json.loads(f.env["lifecycle_foundations"]["policy_json"])
    tenant = candidate["tenants"][f.env["org_id"]]
    account = "000000000003"
    tenant["permitted_target_accounts"].append(account)
    tenant["credential_references"][account] = {
        "credential_id": "30000000-0000-4000-8000-000000000003",
        "credential_service": "aws",
        "credential_label": "registered-cluster",
    }
    return candidate, {
        **f.arguments,
        "target_account": account,
        "policy_json": json.dumps(candidate),
    }


def test_target_account_extension_preserves_existing_policies_and_fences(prepared):
    f = prepared
    candidate, arguments = target_arguments(f)
    value = extension.plan(f.env, f.lock, f.before, **arguments)
    assert value["target_account"] == arguments["target_account"]
    assert json.loads(value["new_configmap"]["data"]["lifecycle.json"]) == candidate
    assert (
        candidate["workspace_policies"]
        == json.loads(f.env["lifecycle_foundations"]["policy_json"])[
            "workspace_policies"
        ]
    )
    changes = extension.replacements(value["before"], value["after"])
    assert len([row for row in changes if row["op"] == "replace"]) == 3
    assert value["before"]["worker_config"] == value["after"]["worker_config"]
    assert value["before"]["binding"] == value["after"]["binding"]


@pytest.mark.parametrize(
    "fault",
    [
        "region",
        "mode",
        "old-reference",
        "workspace",
        "second-account",
        "non-product",
        "wrong-service",
        "unknown-field",
    ],
)
def test_target_extension_cannot_change_other_scope(prepared, fault):
    f = prepared
    candidate, arguments = target_arguments(f)
    tenant = candidate["tenants"][f.env["org_id"]]
    reference = tenant["credential_references"][arguments["target_account"]]
    if fault == "region":
        tenant["permitted_regions"].append("eu-west-1")
    elif fault == "mode":
        tenant["permitted_modes"].append("adopt")
    elif fault == "old-reference":
        for key in tenant["credential_references"]:
            if key != arguments["target_account"]:
                tenant["credential_references"][key]["credential_label"] = "changed"
                break
    elif fault == "workspace":
        candidate["workspace_policies"][f.env["org_id"]][OLD_WORKSPACE][
            "workspace_defaults"
        ] = {"changed": True}
    elif fault == "second-account":
        tenant["permitted_target_accounts"].append("000000000004")
    elif fault == "non-product":
        reference["credential_id"] = "spda1:30000000-0000-5000-8000-000000000003"
    elif fault == "wrong-service":
        reference["credential_service"] = "github"
    else:
        reference["unreviewed"] = True
    arguments["policy_json"] = json.dumps(candidate)
    with pytest.raises((Refusal, ValueError)):
        extension.plan(f.env, f.lock, f.before, **arguments)
