"""Paused native projections and live-proof activation boundaries."""

import copy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from installation import paid_worker
from installation.config import LABEL, Refusal
from installation.controller_profiles import DIRECTORY, PATH, projection
from installation.runner import Installer

from .test_controller_profiles import _with_registered_profile


@pytest.fixture
def native(environment, release):
    account, region = environment["account_id"], environment["region"]
    environment["api_adapters"] = {
        "vault": {
            "url": "https://abcdefghij.execute-api.us-east-1.amazonaws.com/dev",
            "auth": "api-producer-iam",
            "transport": {
                "namespace": "gateway",
                "service": "gateway",
                "port": 80,
                "target_port": 8080,
                "selector": {"app": "gateway"},
                "security": "reviewed-cluster-http",
            },
        },
        "dispatcher": {
            "role_arn": f"arn:aws:iam::{account}:role/producer",
            "endpoint": f"https://abcdefghij.execute-api.{region}.amazonaws.com/dev",
            "api_id": "abcdefghij",
            "region": region,
            "stage": "dev",
            "operation_database_secret_ref": {
                "name": "api-operation-database",
                "key": "dsn",
            },
        },
        "verification": {
            "workspace_id": environment["workspace_id"],
            "connection_id": "50000000-0000-0000-0000-000000000005",
            "credential_id": "existing-credential",
            "service": "aws",
            "label": "existing",
        },
    }
    environment["paid_worker"] = {
        "mode": "native-controller",
        "namespace": environment["namespace"],
        "role_arn": f"arn:aws:iam::{account}:role/native-paid-worker",
        "queue_observer_role_arn": f"arn:aws:iam::{account}:role/queue-observer",
        "queue_url": f"https://sqs.{region}.amazonaws.com/{account}/paid",
        "queue_arn": f"arn:aws:sqs:{region}:{account}:paid",
        "database_secret": "paid-database",
        "workspace_credentials_secret": "paid-workspaces",
        "provider_secret": "paid-provider",
        "provider_role_arn": "arn:aws:iam::000000000002:role/example",
        "operation_schema": "superplane_operations",
        "skypilot_url": f"http://skypilot-api.{environment['skypilot_namespace']}.svc.cluster.local:46580",
        "management_api_server": "https://management.example.test",
        "node_selector": {"kubernetes.io/arch": "amd64"},
        "max_replica_count": 2,
        "active_deadline_seconds": 600,
        "egress": {
            key: {"cidr": f"10.0.1.{index}/32", "port": 443}
            for index, key in enumerate(
                ("gateway", "sts", "database", "skypilot", "workspace", "management"), 1
            )
        },
    }
    release["images"][paid_worker.COMPONENT] = "sha256:" + "9" * 64
    release["image_sources"][paid_worker.COMPONENT] = {
        "registry": f"{account}.dkr.ecr.{region}.amazonaws.com",
        "repository": "adp-" + paid_worker.COMPONENT,
        "source_revision": release["source_revision"],
    }
    return environment, release


def test_omitted_paid_worker_preserves_default(environment, release):
    docs = [{"metadata": {"labels": {LABEL: "owned"}}}]
    before = copy.deepcopy(docs)
    paid_worker.validate(environment, release)
    paid_worker.project(environment, release, docs)
    paid_worker.require_activation_available(environment)
    assert docs == before


@pytest.mark.parametrize(
    "key,value",
    [
        ("mode", "workspace-lifecycle"),
        ("binding_receipt", {"verified": True}),
        ("namespace", "foreign"),
        ("operation_schema", "public"),
        ("max_replica_count", True),
        ("active_deadline_seconds", 3601),
        ("workspace_credentials_secret", "superplane-workspace-access"),
        ("queue_arn", "arn:aws:sqs:us-east-1:111111111111:paid"),
    ],
)
def test_native_projection_rejects_unsupported_or_ambiguous_inputs(native, key, value):
    env, lock = native
    env["paid_worker"][key] = value
    with pytest.raises(Refusal):
        paid_worker.validate(env, lock)


@pytest.mark.parametrize("problem", ["missing", "pending", "reused", "wrong-source"])
def test_paid_image_is_a_separate_reviewed_release(native, problem):
    env, lock = native
    if problem == "missing":
        lock["images"].pop(paid_worker.COMPONENT)
    elif problem == "pending":
        lock["pending_images"][paid_worker.COMPONENT] = {}
    elif problem == "reused":
        lock["images"][paid_worker.COMPONENT] = lock["images"]["superplane-executor"]
    else:
        lock["image_sources"][paid_worker.COMPONENT]["source_revision"] = "b" * 40
    with pytest.raises(Refusal):
        paid_worker.validate(env, lock)


@pytest.mark.parametrize(
    "fault",
    [None, "registry", "repository", "source", "digest", "pending", "reused", "flag"],
)
def test_retained_worker_keeps_truthful_independent_source_and_image_guards(
    native, fault
):
    env, lock = native
    source = lock["image_sources"][paid_worker.COMPONENT]
    source["source_revision"] = "b" * 40
    with pytest.raises(Refusal):
        paid_worker.validate(env, lock)
    if fault == "registry":
        source["registry"] = "foreign.example.test"
    elif fault == "repository":
        source["repository"] = "adp-superplane-api"
    elif fault == "source":
        source["source_revision"] = "unreviewed"
    elif fault == "digest":
        lock["images"][paid_worker.COMPONENT] = "sha256:" + "0" * 64
    elif fault == "pending":
        lock["pending_images"][paid_worker.COMPONENT] = {}
    elif fault == "reused":
        lock["images"][paid_worker.COMPONENT] = lock["images"]["superplane-executor"]
    before = copy.deepcopy(lock)
    if fault:
        with pytest.raises(Refusal):
            paid_worker.validate(
                env, lock, retain_worker=1 if fault == "flag" else True
            )
    else:
        paid_worker.validate(env, lock, retain_worker=True)
    assert lock == before


def test_native_source_projection_is_paused_without_lifecycle_mounts(native):
    env, lock = native
    paid_worker.validate(env, lock)
    docs = [{"metadata": {"labels": {LABEL: "owned"}}}]
    paid_worker.project(env, lock, docs)
    by_kind = {
        doc["kind"]: doc
        for doc in docs[1:]
        if doc["metadata"]["name"] != "superplane-paid-worker-binding"
    }
    scaled = by_kind["ScaledJob"]
    assert scaled["metadata"]["annotations"]["autoscaling.keda.sh/paused"] == "true"
    assert scaled["spec"]["maxReplicaCount"] == env["paid_worker"]["max_replica_count"]
    pod = scaled["spec"]["jobTargetRef"]["template"]["spec"]
    worker = pod["containers"][0]
    assert "command" not in worker and "args" not in worker
    assert worker["image"].endswith("@" + lock["images"][paid_worker.COMPONENT])
    assert not {"state", "policy"} & {volume["name"] for volume in pod["volumes"]}
    assert not any("LIFECYCLE" in value["name"] for value in worker["env"])
    assert {value["name"]: value.get("value") for value in worker["env"]}[
        "SUPERPLANE_PAID_WORKER_MODE"
    ] == "native-controller"
    assert by_kind["NetworkPolicy"]["spec"]["egress"] == []
    assert all(
        mount["name"] == "task" for mount in pod["initContainers"][0]["volumeMounts"]
    )
    assert paid_worker.preparation_report(env, lock)["activation_available"] is False


def test_registered_profiles_reach_only_the_native_worker_read_only(native):
    env, lock = native
    _with_registered_profile(env)
    from installation.manifests import render

    docs = render(env, lock)
    profile = projection(env)
    api = next(
        doc
        for doc in docs
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] == "superplane-api"
    )
    worker = next(doc for doc in docs if doc["kind"] == "ScaledJob")
    pod = worker["spec"]["jobTargetRef"]["template"]["spec"]
    volume = next(
        item for item in pod["volumes"] if item["name"] == "controller-profiles"
    )
    mount = next(
        item
        for item in pod["containers"][0]["volumeMounts"]
        if item["name"] == "controller-profiles"
    )
    assert volume["configMap"] == {
        "name": profile["name"],
        "optional": False,
        "items": [{"key": "profiles.json", "path": "profiles.json"}],
    }
    assert mount == {
        "name": "controller-profiles",
        "mountPath": DIRECTORY,
        "readOnly": True,
    }
    assert {item["name"]: item.get("value") for item in pod["containers"][0]["env"]}[
        "SUPERPLANE_CONTROLLER_PROFILES_FILE"
    ] == PATH
    assert next(
        item
        for item in api["spec"]["template"]["spec"]["volumes"]
        if item["name"] == "controller-profiles"
    )["configMap"] == {"defaultMode": 420, **volume["configMap"]}
    assert all(
        item["name"] != "controller-profiles"
        for item in pod["initContainers"][0]["volumeMounts"]
    )
    assert worker["metadata"]["annotations"]["autoscaling.keda.sh/paused"] == "true"


def test_registered_profiles_do_not_enter_lifecycle_worker(native):
    env, lock = native
    _with_registered_profile(env)
    lifecycle_config(env)
    docs = [{"metadata": {"labels": {LABEL: "owned"}}}]
    paid_worker.project(env, lock, docs)
    pod = next(doc for doc in docs if doc.get("kind") == "ScaledJob")["spec"][
        "jobTargetRef"
    ]["template"]["spec"]
    assert not any(item["name"] == "controller-profiles" for item in pod["volumes"])
    assert not any(
        item["name"] == "SUPERPLANE_CONTROLLER_PROFILES_FILE"
        for item in pod["containers"][0]["env"]
    )


def test_valid_native_installer_plan_remains_preparation_only(native, tmp_path):
    env, lock = native
    commands = Mock()
    installer = Installer(env, lock, tmp_path, commands)
    scaled = next(doc for doc in installer.docs if doc["kind"] == "ScaledJob")
    assert scaled["metadata"]["annotations"]["autoscaling.keda.sh/paused"] == "true"
    assert scaled["spec"]["maxReplicaCount"] == env["paid_worker"]["max_replica_count"]
    report = paid_worker.preparation_report(installer.env, lock)
    assert report["paid_worker_image"].endswith(
        "@" + lock["images"][paid_worker.COMPONENT]
    )
    assert report["activation_available"] is False
    assert report["shared_binding_verified"] is False
    paid_worker.require_activation_available(env)
    commands.call.assert_not_called()


def test_native_modes_require_valid_configuration_before_external_work(native):
    env, _ = native
    paid_worker.require_activation_available(env)
    env["paid_worker"]["operation_schema"] = env["database"]["schema"]
    with pytest.raises(Refusal, match="separate domain and operation schemas"):
        paid_worker.require_activation_available(env)


@pytest.mark.parametrize(
    "cidr", ["169.254.169.254/32", "169.254.170.2/32", "fe80::/128"]
)
def test_prepared_network_intent_rejects_link_local_endpoints(native, cidr):
    env, lock = native
    env["paid_worker"]["egress"]["gateway"]["cidr"] = cidr
    with pytest.raises(Refusal, match="routable host CIDRs"):
        paid_worker.validate(env, lock)


def test_verified_caller_receipt_cannot_bypass_worker_activation_gate(native):
    from installation import adapter_staging

    env, _ = native
    installer = SimpleNamespace(
        env=env,
        receipt={"adapter_stage": {"state": "unverified"}},
        apply=Mock(),
        save=Mock(),
    )
    with pytest.raises(Refusal, match="fresh unchanged verification"):
        adapter_staging.activate(installer)
    installer.apply.assert_not_called()
    installer.save.assert_not_called()


def lifecycle_config(env):
    env["paid_worker"].pop("workspace_credentials_secret", None)
    env["paid_worker"].pop("provider_secret", None)
    env["paid_worker"].pop("provider_role_arn", None)
    env["paid_worker"].update(
        mode="native-lifecycle",
        operation_schema="superplane_operations",
        lifecycle_policy_configmap="reviewed-lifecycle-policy",
        lifecycle_state_claim="reviewed-lifecycle-state",
        lifecycle_policy_sha256="a" * 64,
    )


def test_three_hour_worker_requires_lifecycle_mode_and_preserves_explicit_deadline(
    native,
):
    env, lock = native
    env["paid_worker"]["active_deadline_seconds"] = 10800
    with pytest.raises(Refusal):
        paid_worker.validate(env, lock)
    lifecycle_config(env)
    paid_worker.validate(env, lock)
    docs = [{"metadata": {"labels": {LABEL: "owned"}}}]
    paid_worker.project(env, lock, docs)
    scaled = next(doc for doc in docs if doc.get("kind") == "ScaledJob")
    assert scaled["spec"]["jobTargetRef"]["activeDeadlineSeconds"] == 10800
    assert scaled["metadata"]["annotations"]["autoscaling.keda.sh/paused"] == "true"
    for invalid in (10801, True, "10800"):
        env["paid_worker"]["active_deadline_seconds"] = invalid
        with pytest.raises(Refusal):
            paid_worker.validate(env, lock)


def test_lifecycle_projection_preserves_reviewed_mounts_and_separates_schemas(native):
    env, lock = native
    lifecycle_config(env)
    paid_worker.validate(env, lock)
    docs = [{"metadata": {"labels": {LABEL: "owned"}}}]
    paid_worker.project(env, lock, docs)
    by_kind = {
        doc["kind"]: doc
        for doc in docs[1:]
        if doc["metadata"]["name"] != "superplane-paid-worker-binding"
    }
    job = by_kind["ScaledJob"]
    assert job["spec"]["maxReplicaCount"] == env["paid_worker"]["max_replica_count"]
    assert job["metadata"]["annotations"]["autoscaling.keda.sh/paused"] == "true"
    pod = job["spec"]["jobTargetRef"]["template"]["spec"]
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["policy"]["configMap"]["name"] == "reviewed-lifecycle-policy"
    assert (
        volumes["state"]["persistentVolumeClaim"]["claimName"]
        == "reviewed-lifecycle-state"
    )
    assert {v["key"] for v in volumes["database"]["secret"]["items"]} == {
        "domain-dsn",
        "execution-dsn",
        "ca.pem",
    }
    data = by_kind["ConfigMap"]["data"]
    assert data["SUPERPLANE_DOMAIN_SCHEMA"] == "superplane"
    assert data["SUPERPLANE_OPERATION_SCHEMA"] == "superplane_operations"
    assert by_kind["NetworkPolicy"]["spec"]["egress"] == []


def test_temporary_volume_has_room_for_terraform_provider_downloads(native):
    # Issue #10260's investigation: the worker's /tmp is Terraform's own working
    # directory, including `terraform init`'s provider plugin downloads (the
    # hashicorp/aws provider alone is well over 64Mi uncompressed). A blanket
    # 64Mi/Memory default sized for the small token/credential scratch files the
    # *other* emptyDir volumes hold left every real-account workspace
    # provisioning attempt failing with "no space left on device" partway
    # through `terraform init` -- confirmed live.
    env, lock = native
    lifecycle_config(env)
    paid_worker.validate(env, lock)
    docs = [{"metadata": {"labels": {LABEL: "owned"}}}]
    paid_worker.project(env, lock, docs)
    job = next(d for d in docs[1:] if d["kind"] == "ScaledJob")
    pod = job["spec"]["jobTargetRef"]["template"]["spec"]
    volumes = {v["name"]: v for v in pod["volumes"]}
    temporary = volumes["temporary"]["emptyDir"]
    assert temporary.get("medium") != "Memory"
    assert temporary["sizeLimit"] == "1Gi"
    # The small-file volumes are untouched by this fix.
    for name in ("task", "private"):
        assert volumes[name]["emptyDir"] == {"medium": "Memory", "sizeLimit": "64Mi"}


@pytest.mark.parametrize(
    "key,value",
    [
        ("operation_schema", "superplane"),
        ("lifecycle_policy_configmap", "../policy"),
        ("lifecycle_state_claim", ""),
        ("lifecycle_policy_sha256", "approved"),
    ],
)
def test_lifecycle_requires_separated_schemas_and_pinned_policy(native, key, value):
    env, lock = native
    lifecycle_config(env)
    env["paid_worker"][key] = value
    with pytest.raises(Refusal):
        paid_worker.validate(env, lock)


@pytest.mark.parametrize("mode", ["native-lifecycle", "native-controller"])
def test_native_activation_repeats_proof_before_worker_enable(
    native, monkeypatch, mode
):
    from installation import lifecycle_worker

    from installation import activation_write

    monkeypatch.setattr(
        activation_write, "apply", lambda i, before, after: i.apply(after)
    )

    env, lock = native
    if mode == "native-lifecycle":
        lifecycle_config(env)
    events = []
    installer = SimpleNamespace(
        env=env,
        lock=lock,
        receipt={
            "adapter_stage": {
                "native_worker": {
                    "snapshot": {"uid": "selected"},
                    "proof": {"binding_sha256": "a" * 64},
                }
            }
        },
        apply=lambda docs: events.append(("apply", docs)),
    )
    monkeypatch.setattr(
        lifecycle_worker,
        "installed_snapshot",
        lambda _, active=False: (
            events.append(("snapshot", active)) or {"uid": "selected"}
        ),
    )
    monkeypatch.setattr(
        lifecycle_worker,
        "proof",
        lambda _, state: (
            events.append(("proof", state))
            or {"state": state, "binding_sha256": "a" * 64}
        ),
    )
    monkeypatch.setattr(
        lifecycle_worker,
        "worker_documents",
        lambda _, active=False: ["active" if active else "paused"],
    )
    assert lifecycle_worker.activate(installer) == {
        "state": "executable",
        "binding_sha256": "a" * 64,
    }
    assert events == [
        ("snapshot", False),
        ("proof", "prepared"),
        ("apply", ["active"]),
        ("snapshot", True),
        ("proof", "executable"),
    ]


def test_native_activation_refuses_replaced_preparation_before_mutation(
    native, monkeypatch
):
    from installation import lifecycle_worker

    env, lock = native
    lifecycle_config(env)
    installer = SimpleNamespace(
        env=env,
        lock=lock,
        receipt={
            "adapter_stage": {
                "native_worker": {
                    "snapshot": {"uid": "selected"},
                    "proof": {"binding_sha256": "a" * 64},
                }
            }
        },
        apply=Mock(),
    )
    monkeypatch.setattr(
        lifecycle_worker, "installed_snapshot", lambda _: {"uid": "replaced"}
    )
    with pytest.raises(Refusal, match="changed before activation"):
        lifecycle_worker.activate(installer)
    installer.apply.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [None, "stale", "wrong-role", "caller-receipt", "nonquiescent", "wrong-mode"],
)
@pytest.mark.parametrize("mode", ["native-lifecycle", "native-controller"])
def test_live_proof_requires_current_exact_protected_response(native, change, mode):
    from datetime import UTC, datetime, timedelta

    from installation import lifecycle_worker

    env, lock = native
    if mode == "native-lifecycle":
        lifecycle_config(env)
    report = {
        "worker_mode": mode,
        **lifecycle_worker.expected_binding(env, lock),
        "version": 1,
        "binding_sha256": "a" * 64,
        "checked_at": datetime.now(UTC).isoformat(),
        "installed": True,
        "state": "prepared",
        "quiescent": True,
        "domain": "superplane",
        "org_id": env["org_id"],
        "adp_org_id": env["adp_org_id"],
        "domain_schema": env["database"]["schema"],
    }
    if change == "wrong-mode":
        report["worker_mode"] = (
            "native-controller" if mode == "native-lifecycle" else "native-lifecycle"
        )
    if change == "stale":
        report["checked_at"] = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()
    if change == "wrong-role":
        report["worker_role_arn"] += "-replacement"
    if change == "caller-receipt":
        report = {"verified": True}
    if change == "nonquiescent":
        report["quiescent"] = False
    installer = SimpleNamespace(
        env=env, lock=lock, kube=Mock(return_value=report), json=lambda value: value
    )
    if change:
        with pytest.raises(Refusal):
            lifecycle_worker.proof(installer, "prepared")
    else:
        assert lifecycle_worker.proof(installer, "prepared") == report
    assert installer.kube.call_args.kwargs["data"]
    assert "python" in installer.kube.call_args.args


def test_activation_keeps_exact_network_endpoints_and_inert_source(native):
    from installation import lifecycle_worker

    env, lock = native
    lifecycle_config(env)
    docs = [
        {
            "kind": "Namespace",
            "metadata": {"name": "source", "labels": {LABEL: "owned"}},
        }
    ]
    paid_worker.project(env, lock, docs)
    installer = SimpleNamespace(env=env, docs=docs)
    active = lifecycle_worker.worker_documents(installer, active=True)
    job = next(d for d in active if d["kind"] == "ScaledJob")
    network = next(d for d in active if d["kind"] == "NetworkPolicy")
    assert job["spec"]["maxReplicaCount"] == env["paid_worker"]["max_replica_count"]
    assert job["metadata"]["annotations"]["autoscaling.keda.sh/paused"] == "false"
    assert {r["to"][0]["ipBlock"]["cidr"] for r in network["spec"]["egress"][:-1]} == {
        v["cidr"] for v in env["paid_worker"]["egress"].values()
    }
    assert (
        next(d for d in docs if d["kind"] == "ScaledJob")["spec"]["maxReplicaCount"]
        == env["paid_worker"]["max_replica_count"]
    )
    original = next(d for d in docs if d["kind"] == "ScaledJob")
    assert original["metadata"]["annotations"]["autoscaling.keda.sh/paused"] == "true"


@pytest.mark.parametrize("worker_ready", [False, True])
def test_api_admission_waits_for_executable_worker_and_restores_on_failure(
    native, monkeypatch, worker_ready
):
    from datetime import UTC, datetime, timedelta

    from installation import adapter_staging, lifecycle_worker

    from installation import activation_write

    monkeypatch.setattr(
        activation_write, "apply", lambda i, before, after: i.apply(after)
    )

    env, lock = native
    lifecycle_config(env)
    events = []
    now = datetime.now(UTC)
    stage = {
        "state": "verified-disabled",
        "verified_at": now.isoformat(),
        "credential_metadata": {
            "evidence_expires_at": (now + timedelta(minutes=3)).isoformat()
        },
        "binding": {"source": "exact"},
        "deployment_uid": "api",
    }
    installer = SimpleNamespace(
        env=env,
        lock=lock,
        receipt={"adapter_stage": stage},
        docs=[],
        save=Mock(),
        apply=lambda docs: events.append("API enabled"),
    )
    monkeypatch.setattr(adapter_staging, "snapshot", lambda _: {"source": "exact"})
    monkeypatch.setattr(
        adapter_staging, "wait_api", lambda _: {"metadata": {"uid": "api"}}
    )
    monkeypatch.setattr(adapter_staging, "api_document", lambda _: {})
    monkeypatch.setattr(adapter_staging, "project", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        adapter_staging, "restore_disabled", lambda _: events.append("restore disabled")
    )

    def activate(_):
        events.append("worker executable proof")
        if not worker_ready:
            raise Refusal("executable proof failed")
        return {"state": "executable"}

    monkeypatch.setattr(lifecycle_worker, "activate", activate)
    if worker_ready:
        adapter_staging.activate(installer)
        assert events == ["worker executable proof", "API enabled"]
        assert stage["state"] == "activated-awaiting-full-verification"
    else:
        with pytest.raises(Refusal, match="executable proof failed"):
            adapter_staging.activate(installer)
        assert events == ["worker executable proof", "restore disabled"]


def test_shared_quiescence_uses_new_image_without_old_api_or_worker_mutation(
    native, monkeypatch
):
    from datetime import UTC, datetime

    from installation import adapter_staging, lifecycle_worker

    env, lock = native
    lifecycle_config(env)
    env["timeout_seconds"] = 120
    role = {
        "role_arn": env["api_adapters"]["dispatcher"]["role_arn"],
        "role_id": "AROAEXACT",
    }
    monkeypatch.setattr(adapter_staging, "role_identity", lambda *_: role)
    docs = [
        {
            "kind": "Namespace",
            "metadata": {"name": env["namespace"], "labels": {LABEL: "owned"}},
        },
        {
            "kind": "ServiceAccount",
            "metadata": {
                "name": "superplane-api",
                "namespace": env["namespace"],
                "labels": {LABEL: "owned"},
                "annotations": {"eks.amazonaws.com/role-arn": role["role_arn"]},
            },
        },
    ]
    report = {
        "version": 1,
        "checked_at": datetime.now(UTC).isoformat(),
        "installed": False,
        "state": "quiescent",
        "quiescent": True,
        "domain": "superplane",
        "org_id": env["org_id"],
        "adp_org_id": env["adp_org_id"],
    }
    installer = SimpleNamespace(
        env=env,
        lock=lock,
        owner="owned",
        docs=docs,
        receipt={},
        aws=Mock(return_value={"cluster": {}}),
        json=lambda v: v,
        kube=Mock(return_value=report),
        apply=Mock(),
        wait_job=Mock(),
        save=Mock(),
        existing=Mock(side_effect=AssertionError("old API must not be used")),
    )
    assert lifecycle_worker.quiescence_job(installer) == report
    rendered = installer.apply.call_args.args[0]
    assert {d["kind"] for d in rendered} == {
        "Namespace",
        "ServiceAccount",
        "NetworkPolicy",
        "Job",
    }
    job = next(d for d in rendered if d["kind"] == "Job")
    pod = job["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "superplane-api"
    assert pod["containers"][0]["image"].endswith(
        "@" + lock["images"]["superplane-api"]
    )
    assert not pod.get("volumes")
    assert not pod["containers"][0].get("envFrom")
    assert all("DATABASE" not in e["name"] for e in pod["containers"][0]["env"])
    assert installer.kube.call_args.args[0] == "logs"
    assert (
        installer.receipt["shared_execution_quiescence"]["proof"]["installed"] is False
    )


def test_absent_api_does_not_skip_shared_quiescence(native, monkeypatch):
    from installation import adapter_staging, lifecycle_worker

    env, _ = native
    lifecycle_config(env)
    installer = SimpleNamespace(env=env, receipt={}, existing=lambda _: None)
    monkeypatch.setattr(adapter_staging, "api_document", lambda _: {})
    check = Mock(side_effect=Refusal("shared active operations"))
    monkeypatch.setattr(lifecycle_worker, "quiescence_job", check)
    with pytest.raises(Refusal, match="shared active operations"):
        adapter_staging.require_quiescent(installer)
    check.assert_called_once_with(installer)
    assert "adapter_quiescence" not in installer.receipt


def test_upgrade_checks_shared_store_after_role_plan_before_worker_resources(
    native, monkeypatch, tmp_path
):
    from contextlib import nullcontext

    from installation import adapter_staging, lifecycle_worker

    env, _ = native
    lifecycle_config(env)
    events = []
    monkeypatch.setattr(
        adapter_staging,
        "require_quiescent",
        lambda _, **kwargs: events.append(("domain-check", kwargs)),
    )

    def shared(_):
        events.append(("shared-new-image-check", {}))
        raise Refusal("existing shared operation")

    monkeypatch.setattr(lifecycle_worker, "quiescence_job", shared)
    installer = SimpleNamespace(
        env=env,
        receipt={"plan_sha256": "reviewed", "completed": []},
        preflight=Mock(),
        exclusive=nullcontext,
        disable_route=Mock(),
        directory=tmp_path,
        commands=SimpleNamespace(
            call=lambda *a, **k: events.append(("approved-role-plan", {}))
        ),
        foundations=Mock(),
        save=Mock(),
    )
    installer.phase = lambda name, function: function()
    with pytest.raises(Refusal, match="existing shared operation"):
        Installer.execute(installer, "reviewed", "private-token")
    assert events == [
        ("domain-check", {"shared": False}),
        ("approved-role-plan", {}),
        ("shared-new-image-check", {}),
    ]
    installer.foundations.assert_not_called()


def test_native_lifecycle_needs_only_database_secret_and_no_controller_sidecar(native):
    env, lock = native
    lifecycle_config(env)
    paid_worker.validate(env, lock)
    docs = [{"metadata": {"labels": {LABEL: "owned"}}}]
    paid_worker.project(env, lock, docs)
    pod = next(d for d in docs[1:] if d["kind"] == "ScaledJob")["spec"]["jobTargetRef"][
        "template"
    ]["spec"]
    assert not pod.get("initContainers")
    assert {v["name"] for v in pod["volumes"] if "secret" in v} == {"database"}
    assert not {"workspaces", "provider"} & {
        v["name"] for v in pod["containers"][0]["volumeMounts"]
    }
    assert not {
        "SUPERPLANE_WORKSPACE_CREDENTIALS_DIR",
        "SKYPILOT_SERVICE_TOKEN_FILE",
    } & {v["name"] for v in pod["containers"][0]["env"]}
    env["paid_worker"]["provider_secret"] = "unused-placeholder"
    with pytest.raises(Refusal):
        paid_worker.validate(env, lock)


def test_native_controller_retains_real_workload_secret_contract(native):
    env, lock = native
    docs = [{"metadata": {"labels": {LABEL: "owned"}}}]
    paid_worker.project(env, lock, docs)
    pod = next(d for d in docs[1:] if d["kind"] == "ScaledJob")["spec"]["jobTargetRef"][
        "template"
    ]["spec"]
    assert len(pod["initContainers"]) == 1
    assert {v["name"] for v in pod["volumes"] if "secret" in v} == {
        "database",
        "workspaces",
        "provider",
    }
    del env["paid_worker"]["provider_secret"]
    with pytest.raises(Refusal):
        paid_worker.validate(env, lock)


def test_controller_api_uses_shared_operation_schema_without_lifecycle_storage(native):
    from installation import api_adapters, lifecycle_worker
    import json

    env, lock = native
    docs = [
        {
            "kind": "Deployment",
            "metadata": {
                "name": "superplane-api",
                "namespace": env["namespace"],
                "labels": {LABEL: "owned"},
            },
            "spec": {"template": {"spec": {"containers": [{"env": []}]}}},
        }
    ]
    api_adapters.project(env, docs)
    lifecycle_worker.project_api(env, lock, docs)
    pod = docs[0]["spec"]["template"]["spec"]
    values = {v["name"]: v for v in pod["containers"][0]["env"]}
    assert values["SUPERPLANE_PAID_WORKER_MODE"]["value"] == "native-controller"
    assert values["SUPERPLANE_OPERATION_DB_SCHEMA"]["value"] == "superplane_operations"
    assert values["CURRENT_IDENTITY_ENFORCED"]["value"] == "true"
    assert values["SUPERPLANE_OPERATION_DISPATCH_ENABLED"]["value"] == "false"
    assert (
        values["SUPERPLANE_OPERATION_DATABASE_URL"]["valueFrom"]["secretKeyRef"]["name"]
        == "api-operation-database"
    )
    assert "SUPERPLANE_LIFECYCLE_CONFIG_FILE" not in values
    assert {v["name"] for v in pod["volumes"]} == {"paid-worker-binding"}
    assert json.loads(
        docs[1]["data"]["binding.json"]
    ) == lifecycle_worker.expected_binding(env, lock)


@pytest.fixture
def mixed_nebius_management(native):
    from .test_controller_profiles import _with_nebius_profile
    from .test_management_workspace import configured

    env, lock, authority, *_ = configured(*native)
    env["api_adapters"]["dispatcher"]["role_arn"] = env["management_workspace"][
        "bootstrap_role_arn"
    ]
    old = copy.deepcopy(
        _with_registered_profile(env)["registered_profiles"]["approved-spot"]
    )
    profile = _with_nebius_profile(env)
    target = authority["target"]
    authority["issuer"]["access_entry_arn"] = authority["issuer"][
        "access_entry_arn"
    ].replace("access-entry/shared/", f"access-entry/{target['cluster_name']}/")
    profile["selector"] = {
        key: value
        for key, value in profile.pop("binding").items()
        if key
        in {
            "aws_account_id",
            "product_id",
            "project_id",
            "credential_reference_id",
            "role_arn",
        }
    }
    profile["selector"].update(
        aws_account_id=target["account_id"],
        role_arn=f"arn:aws:iam::{target['account_id']}:role/management-product",
    )
    profile["plan"].update(
        cluster_id=authority["cluster_id"],
        cluster_arn=target["cluster_arn"],
        provider_account_id=target["account_id"],
        endpoint=target["endpoint"],
        certificate_authority=target["certificate_authority_data"],
        namespace=env["namespace"],
        credential_reference={
            "credential_service": "aws",
            "credential_label": "management",
            "credential_id": profile["selector"]["credential_reference_id"],
        },
        hybrid={"role_arn": f"arn:aws:iam::{target['account_id']}:role/hybrid-node"},
    )
    env["controller_profiles"]["tenants"][env["org_id"]]["registered_profiles"][
        "approved-spot"
    ] = old
    return env, lock, profile, old


@pytest.mark.parametrize("retain_worker", [False, True])
def test_nebius_join_identity_is_not_aws_compute_identity(
    mixed_nebius_management, retain_worker
):
    from installation.config import validate

    env, lock, profile, old = mixed_nebius_management
    before = copy.deepcopy(env["paid_worker"])
    assert profile["selector"]["role_arn"] != before["provider_role_arn"]
    assert old["binding"]["role_arn"] == before["provider_role_arn"]
    # The ordinary automatic-release path and paused maintenance use this same
    # full environment validation; neither needs a new bypass/retention flag.
    validate(
        env,
        lock,
        control_plane_only=env.get("control_plane_only", False),
        retain_worker=retain_worker,
    )
    assert env["paid_worker"] == before


@pytest.mark.parametrize(
    "fault",
    [
        "aws-role",
        "compute-credential",
        "aws-account",
        "aws-credential",
        "aws-credential-shape",
        "hybrid-role",
        "management-endpoint",
        "management-cluster-id",
    ],
)
def test_mixed_profiles_retain_compute_and_hybrid_binding_checks(
    mixed_nebius_management, fault
):
    env, lock, profile, old = mixed_nebius_management
    if fault == "aws-role":
        old["binding"]["role_arn"] = "arn:aws:iam::000000000002:role/other"
    elif fault == "compute-credential":
        profile["plan"]["compute_connection"]["credential_id"] = "invalid"
    elif fault == "aws-account":
        profile["plan"]["provider_account_id"] = "000000000003"
    elif fault == "aws-credential":
        profile["plan"]["credential_reference"]["credential_id"] = "wrong"
    elif fault == "aws-credential-shape":
        profile["plan"]["credential_reference"] = []
    elif fault == "hybrid-role":
        profile["plan"]["hybrid"]["role_arn"] = "arn:aws:iam::000000000003:role/foreign"
    elif fault == "management-endpoint":
        profile["plan"]["endpoint"] = "https://other.example.test"
    else:
        profile["plan"]["cluster_id"] = "00000000-0000-4000-8000-000000000099"
    with pytest.raises(Refusal, match="provider identity"):
        paid_worker.validate(env, lock)


def test_nebius_dedicated_target_remains_valid_beside_management(
    mixed_nebius_management,
):
    env, lock, profile, _ = mixed_nebius_management
    plan = profile["plan"]
    plan.update(
        cluster_id="00000000-0000-4000-8000-000000000099",
        cluster_arn=f"arn:aws:eks:us-west-2:{plan['provider_account_id']}:cluster/other",
        endpoint="https://other.example.test",
    )
    paid_worker.validate(env, lock)


def test_nebius_full_binding_must_match_its_target(mixed_nebius_management):
    env, lock, profile, _ = mixed_nebius_management
    plan = profile["plan"]
    profile["binding"] = {
        **profile.pop("selector"),
        "region": env["region"],
        "cluster_arn": plan["cluster_arn"],
        "endpoint": plan["endpoint"],
        "namespace": plan["namespace"],
        "namespace_uid": "00000000-0000-4000-8000-000000000001",
        "cluster_created_at": "2026-01-01T00:00:00+00:00",
    }
    paid_worker.validate(env, lock)
    profile["binding"]["endpoint"] = "https://other.example.test"
    with pytest.raises(Refusal, match="provider identity"):
        paid_worker.validate(env, lock)


@pytest.fixture
def mixed_aws_management(mixed_nebius_management):
    env, lock, profile, old = mixed_nebius_management
    env["direct_execution"] = True
    plan = profile["plan"]
    plan.pop("compute_connection")
    plan.pop("region")
    plan.update(
        provider="aws",
        spot=True,
        bootstrap_mode="skypilot-hybrid",
        aws_native_placement={"version": 1, "instance_profile": "management-compute"},
    )
    return env, lock, profile, old


@pytest.mark.parametrize("retain_worker", [False, True])
def test_aws_hybrid_uses_product_identity_beside_existing_worker(
    mixed_aws_management, retain_worker
):
    from installation.config import validate

    env, lock, profile, old = mixed_aws_management
    before = copy.deepcopy(env["paid_worker"])
    assert profile["selector"]["role_arn"] != before["provider_role_arn"]
    assert old["binding"]["role_arn"] == before["provider_role_arn"]
    validate(
        env,
        lock,
        control_plane_only=env.get("control_plane_only", False),
        retain_worker=retain_worker,
    )
    assert env["paid_worker"] == before


@pytest.mark.parametrize(
    "fault",
    [
        "aws-role",
        "aws-account",
        "aws-credential",
        "hybrid-role",
        "management-endpoint",
        "management-cluster-id",
        "purchase-mode",
    ],
)
def test_aws_hybrid_retains_product_and_management_binding_checks(
    mixed_aws_management, fault
):
    env, lock, profile, old = mixed_aws_management
    plan = profile["plan"]
    if fault == "aws-role":
        old["binding"]["role_arn"] = "arn:aws:iam::000000000002:role/other"
    elif fault == "aws-account":
        plan["provider_account_id"] = "000000000003"
    elif fault == "aws-credential":
        plan["credential_reference"]["credential_id"] = "wrong"
    elif fault == "hybrid-role":
        plan["hybrid"]["role_arn"] = "arn:aws:iam::000000000003:role/foreign"
    elif fault == "management-endpoint":
        plan["endpoint"] = "https://other.example.test"
    elif fault == "management-cluster-id":
        plan["cluster_id"] = "00000000-0000-4000-8000-000000000099"
    else:
        plan["spot"] = False
    with pytest.raises(Refusal, match="provider identity"):
        paid_worker.validate(env, lock)


def test_aws_hybrid_other_identity_requires_direct_execution(mixed_aws_management):
    env, lock, _, _ = mixed_aws_management
    env["direct_execution"] = False
    with pytest.raises(Refusal, match="provider identity"):
        paid_worker.validate(env, lock)
