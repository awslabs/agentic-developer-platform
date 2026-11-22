"""Scoped release exercises the installer through a fixture Kubernetes transport."""

import copy
import json
from types import SimpleNamespace

import pytest
import yaml

from installation.config import LABEL, Refusal, validate
from installation.runner import Installer
from . import test_paid_worker
from .test_complete_command import ExternalTools, _cp_only_environment


@pytest.fixture
def paid_native(environment, release):
    return test_paid_worker.native.__wrapped__(environment, release)


class Cluster:
    def __init__(self, docs):
        self.objects = {}
        for doc in docs:
            if doc["kind"] not in {"Deployment", "ScaledJob", "ConfigMap"}:
                continue
            current = copy.deepcopy(doc)
            current["metadata"].update(uid="installed-object", resourceVersion="1")
            if doc["kind"] == "Deployment":
                current["status"] = {"availableReplicas": 1}
            self.objects[(doc["kind"], doc["metadata"]["name"])] = current
        self.calls = []
        self.stale = None

    def kube(self, *args, data=None, **kwargs):
        self.calls.append(args)
        if args[0] == "get":
            value = self.objects.get((args[1], args[2]))
            return SimpleNamespace(
                stdout=json.dumps(value) if value else "", returncode=0
            )
        if args[0] in {"apply", "create"}:
            doc = yaml.safe_load(data)
            key = (doc["kind"], doc["metadata"]["name"])
            current = self.objects.get(key)
            if current:
                doc["status"] = current.get("status", {})
                if self.stale == key:
                    doc["spec"]["template"]["spec"]["containers"][-1]["image"] = (
                        "stale@sha256:" + "a" * 64
                    )
            self.objects[key] = doc
            return SimpleNamespace(stdout=json.dumps(doc), returncode=0)
        if args[0] == "patch":
            from installation.activation_write import parent

            key = (args[1], args[2])
            current = copy.deepcopy(self.objects[key])
            for operation in json.loads(args[-1]):
                container, field = parent(current, operation["path"])
                if operation["op"] == "test":
                    assert container[field] == operation["value"]
                elif operation["op"] == "remove":
                    del container[field]
                else:
                    assert operation["op"] == "add" or field in container
                    container[field] = operation["value"]
            self.objects[key] = current
            return SimpleNamespace(stdout=json.dumps(current), returncode=0)
        assert args[:2] == ("rollout", "status")
        return SimpleNamespace(stdout="", returncode=0)


@pytest.fixture
def scoped(tmp_path, environment, release):
    installer = Installer(environment, release, tmp_path)
    cluster = Cluster(installer.docs)
    installer.kube = cluster.kube
    installer.verify_deployment_identity = lambda: None
    installer.receipt["remote_lock"] = {"etag": "retained"}
    installer.receipt["migration"] = {"schema": release["schema"]["observed"]["head"]}
    return installer, cluster


@pytest.mark.parametrize(
    ("selected", "expected"),
    [
        (["api"], {"superplane-api"}),
        (["executor"], {"superplane-controller"}),
        (["skypilot"], {"skypilot-api"}),
        (
            ["domain"],
            {
                "superplane-api",
                "superplane-controller",
                "superplane-platform-monitor",
                "skypilot-api",
            },
        ),
    ],
)
def test_selected_release_rolls_out_only_requested_images_and_checks(
    scoped, selected, expected
):
    installer, cluster = scoped
    checks = []
    installer.private_services = lambda: checks.append("private")
    installer.verify = lambda token: checks.append(("authenticated", token))
    installer.scoped_release(selected, "fixture-token")
    assert set(installer.receipt["rollout_images"]) == expected
    assert checks == ["private", ("authenticated", "fixture-token")]
    assert installer.receipt["completed"] == [
        "rollout",
        "private-verification",
        "verification",
    ]
    assert [
        args[2].split("/")[-1] for args in cluster.calls if args[0] == "rollout"
    ] == [
        doc["metadata"]["name"]
        for doc in installer.docs
        if doc["kind"] == "Deployment" and doc["metadata"]["name"] in expected
    ]
    assert all(args[0] in {"get", "apply", "rollout"} for args in cluster.calls)


def test_skypilot_authenticated_transport_image_must_match(scoped):
    installer, cluster = scoped
    cluster.stale = ("Deployment", "skypilot-api")
    with pytest.raises(Refusal, match="Rollout does not match"):
        installer.scoped_release(["skypilot"], "fixture-token")
    assert installer.receipt["status"] == "failed"
    assert "private-verification" not in installer.receipt["completed"]


def test_executor_sidecar_image_must_match(scoped):
    installer, cluster = scoped
    cluster.stale = ("Deployment", "superplane-controller")
    with pytest.raises(Refusal, match="Rollout does not match"):
        installer.scoped_release(["executor"], "fixture-token")
    assert "verification" not in installer.receipt["completed"]


def test_scoped_release_refuses_missing_migration_before_mutation(scoped):
    installer, cluster = scoped
    del installer.receipt["migration"]
    with pytest.raises(Refusal, match="completed migration"):
        installer.scoped_release(["api"], "fixture-token")
    assert not cluster.calls


def test_scoped_release_refuses_unowned_object_before_mutation(scoped):
    installer, cluster = scoped
    cluster.objects[("Deployment", "superplane-api")]["metadata"]["labels"][LABEL] = (
        "other"
    )
    with pytest.raises(Refusal, match="existing owned objects"):
        installer.scoped_release(["api"], "fixture-token")
    assert not [args for args in cluster.calls if args[0] in {"apply", "create"}]


def test_scoped_release_keeps_paid_worker_paused(paid_native, tmp_path):
    environment, release = paid_native
    installer = Installer(environment, release, tmp_path)
    cluster = Cluster(installer.docs)
    installer.kube = cluster.kube
    installer.verify_deployment_identity = lambda: None
    installer.receipt["remote_lock"] = {"etag": "retained"}
    installer.receipt["migration"] = {"schema": release["schema"]["observed"]["head"]}
    installer.private_services = lambda: None
    installer.verify = lambda token: None
    installer.scoped_release(["paid-worker"], "fixture-token")
    assert set(installer.receipt["rollout_images"]) == {"superplane-paid-worker"}
    assert (
        cluster.objects[("ScaledJob", "superplane-paid-worker")]["metadata"][
            "annotations"
        ]["autoscaling.keda.sh/paused"]
        == "true"
    )
    assert not [args for args in cluster.calls if args[0] == "rollout"]


def test_scoped_release_refuses_active_paid_worker(paid_native, tmp_path):
    environment, release = paid_native
    installer = Installer(environment, release, tmp_path)
    cluster = Cluster(installer.docs)
    cluster.objects[("ScaledJob", "superplane-paid-worker")]["metadata"]["annotations"][
        "autoscaling.keda.sh/paused"
    ] = "false"
    installer.kube = cluster.kube
    installer.verify_deployment_identity = lambda: None
    installer.receipt["remote_lock"] = {"etag": "retained"}
    installer.receipt["migration"] = {"schema": release["schema"]["observed"]["head"]}
    with pytest.raises(Refusal, match="active paid worker"):
        installer.scoped_release(["paid-worker"], "fixture-token")
    assert not [args for args in cluster.calls if args[0] in {"apply", "create"}]


@pytest.mark.parametrize("fault", [None, "outstanding-work", "foreign-worker"])
def test_successor_disables_quiescent_worker_before_scoped_rollout(
    paid_native, tmp_path, monkeypatch, fault
):
    from installation import adapter_staging, runtime_readiness
    from .test_release_fence import Store

    environment, release = paid_native
    test_paid_worker.lifecycle_config(environment)
    environment["api_adapters"]["dispatcher"]["operation_database_secret_ref"] = {
        "name": "operation-store",
        "key": "dsn",
    }
    installer = Installer(environment, release, tmp_path)
    cluster = Cluster(installer.docs)
    for doc in installer.docs:
        current = copy.deepcopy(doc)
        current["metadata"].update(uid="installed-object", resourceVersion="1")
        if doc["kind"] == "Deployment":
            current["status"] = {"availableReplicas": 1}
        cluster.objects[(doc["kind"], doc["metadata"]["name"])] = current
    worker = cluster.objects[("ScaledJob", "superplane-paid-worker")]
    worker["metadata"]["annotations"]["autoscaling.keda.sh/paused"] = "false"
    if fault == "foreign-worker":
        worker["metadata"]["labels"][LABEL] = "another-owner"

    def kube(*args, **kwargs):
        if args[0] == "exec":
            return SimpleNamespace(
                stdout=json.dumps(
                    {
                        "mode": "management",
                        "operation_dispatch_enabled": False,
                        "paid_admission_enabled": False,
                    }
                )
            )
        return cluster.kube(*args, **kwargs)

    def quiescent(selected):
        assert not [call for call in cluster.calls if call[0] in {"apply", "create"}]
        if fault == "outstanding-work":
            raise Refusal("outstanding work")

    installer.kube = kube
    installer.verify_deployment_identity = lambda: None
    Store().attach(installer)
    installer.begin_promotion(["paid-worker"])
    monkeypatch.setattr(adapter_staging, "require_quiescent", quiescent)
    if fault:
        with pytest.raises(Refusal):
            runtime_readiness.prepare_rollout(installer)
        assert not [call for call in cluster.calls if call[0] in {"apply", "create"}]
    else:
        runtime_readiness.prepare_rollout(installer)
        assert installer.receipt["adapter_stage"]["state"] == "disabled-restored"
        installer.rollout(["paid-worker"])
        current = cluster.objects[("ScaledJob", "superplane-paid-worker")]
        assert (
            current["metadata"]["annotations"]["autoscaling.keda.sh/paused"] == "true"
        )
        assert installer.receipt["completed"] == [
            "adapter-successor-quiescence",
            "adapter-successor-disable",
        ]


@pytest.mark.parametrize("fault", [None, "active", "foreign-binding"])
def test_native_binding_tracks_selected_image_before_worker_rollout(
    paid_native, tmp_path, fault
):
    environment, release = paid_native
    test_paid_worker.lifecycle_config(environment)
    environment["api_adapters"]["dispatcher"]["operation_database_secret_ref"] = {
        "name": "operation-store",
        "key": "dsn",
    }
    installer = Installer(environment, release, tmp_path)
    cluster = Cluster(installer.docs)
    binding = next(
        copy.deepcopy(doc)
        for doc in installer.docs
        if doc["kind"] == "ConfigMap"
        and doc["metadata"]["name"] == "superplane-paid-worker-binding"
    )
    expected = binding["data"]
    binding["data"] = {"binding.json": "old-binding"}
    binding["metadata"].update(uid="installed-binding", resourceVersion="1")
    cluster.objects[("ConfigMap", binding["metadata"]["name"])] = binding
    if fault == "active":
        cluster.objects[("ScaledJob", "superplane-paid-worker")]["metadata"][
            "annotations"
        ]["autoscaling.keda.sh/paused"] = "false"
    elif fault == "foreign-binding":
        binding["metadata"]["labels"][LABEL] = "another-owner"
    installer.kube = cluster.kube
    if fault:
        with pytest.raises(Refusal):
            installer.rollout(["paid-worker"])
        assert not [call for call in cluster.calls if call[0] in {"apply", "create"}]
    else:
        installer.rollout(["paid-worker"])
        assert (
            cluster.objects[("ConfigMap", binding["metadata"]["name"])]["data"]
            == expected
        )
        assert installer.receipt["objects"][0]["kind"] == "ConfigMap"


@pytest.mark.parametrize(
    "interruption", [None, "activation", "activation-recovery", "verification"]
)
def test_scoped_release_activates_verified_adapters_before_readiness(
    environment, release, tmp_path, monkeypatch, interruption
):
    from installation import adapter_staging
    from installation.api_adapters import project
    from .test_api_adapters import adapters
    from .test_release_fence import Store

    environment = adapters.__wrapped__(environment)
    installer = Installer(environment, release, tmp_path)
    prepared_docs = copy.deepcopy(installer.docs)
    cluster = Cluster(installer.docs)
    installer.kube = cluster.kube
    installer.verify_deployment_identity = lambda: None
    Store().attach(installer)
    installer.receipt["migration"] = {"schema": release["schema"]["observed"]["head"]}
    installer.begin_promotion(["api", "domain"])
    effects = []

    def verify(selected, token):
        assert token == "fixture-token"
        effects.append("verify-disabled")
        selected.receipt["adapter_stage"] = {"state": "verified-disabled"}

    def activate(selected):
        effects.append("activate")
        selected.receipt["adapter_stage"]["state"] = "activation-pending"
        if (
            interruption in {"activation", "activation-recovery"}
            and effects.count("activate") == 1
        ):
            raise Refusal("activation interrupted")
        project(environment, selected.docs, active=True)
        selected.apply(
            [
                doc
                for doc in selected.docs
                if doc["kind"] == "Deployment"
                and doc["metadata"]["name"] == "superplane-api"
            ]
        )
        selected.receipt["adapter_stage"]["state"] = (
            "activated-awaiting-full-verification"
        )

    def verify_active(selected):
        effects.append("verify-active")
        api = next(
            doc
            for doc in selected.docs
            if doc["kind"] == "Deployment"
            and doc["metadata"]["name"] == "superplane-api"
        )
        values = {
            value["name"]: value.get("value")
            for value in api["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        assert values["SUPERPLANE_OPERATION_DISPATCH_ENABLED"] == "true"
        if interruption == "verification" and effects.count("verify-active") == 1:
            raise Refusal("verification interrupted")
        selected.receipt["adapter_stage"]["state"] = "activated-and-verified"

    monkeypatch.setattr(
        adapter_staging, "require_quiescent", lambda _: effects.append("quiescence")
    )
    monkeypatch.setattr(adapter_staging, "verify", verify)
    monkeypatch.setattr(adapter_staging, "activate", activate)
    monkeypatch.setattr(adapter_staging, "verify_active", verify_active)
    installer.private_services = lambda: effects.append("private")
    installer.verify = lambda _: effects.append("public")
    if interruption:
        with pytest.raises(Refusal, match="interrupted"):
            installer.scoped_release(["api"], "fixture-token")
        assert "public" not in effects
    else:
        installer.scoped_release(["api"], "fixture-token")
        assert effects == [
            "quiescence",
            "verify-disabled",
            "activate",
            "verify-active",
            "private",
            "public",
        ]
    before = len([call for call in cluster.calls if call[0] in {"apply", "create"}])
    installer.docs = prepared_docs
    if interruption in {"activation", "activation-recovery"}:
        with pytest.raises(Refusal, match="explicit adapter recovery"):
            installer.scoped_release(["api"], "fixture-token")
    else:
        installer.scoped_release(["api"], "fixture-token")
        assert effects[-2:] == ["private", "public"]
    assert effects.count("activate") == 1
    assert (
        len([call for call in cluster.calls if call[0] in {"apply", "create"}])
        == before
    )
    if interruption == "activation-recovery":
        from installation.recovery_journal import RecoveryJournal, retain

        def restore_disabled(selected):
            effects.append("restore-disabled")
            project(environment, selected.docs, active=False)
            selected.receipt["adapter_stage"]["state"] = "disabled-restored"

        monkeypatch.setattr(adapter_staging, "restore_disabled", restore_disabled)
        retain(installer)
        installer.recovery_journal = None
        RecoveryJournal(installer, installer.run_id).restore(installer.run_id)
        installer.scoped_release(["api"], "fixture-token")
        assert effects[-7:] == [
            "restore-disabled",
            "quiescence",
            "verify-disabled",
            "activate",
            "verify-active",
            "private",
            "public",
        ]


def test_expired_activation_readback_requires_confirmed_recovery(
    environment, release, tmp_path, monkeypatch
):
    from installation import adapter_staging, runtime_readiness
    from installation.recovery_journal import RecoveryJournal, retain
    from .test_api_adapters import adapters
    from .test_release_fence import Store

    environment = adapters.__wrapped__(environment)
    installer = Installer(environment, release, tmp_path)
    installer.verify_deployment_identity = lambda: None
    Store().attach(installer)
    installer.begin_promotion(["api", "domain"])
    installer.receipt["adapter_stage"] = {
        "state": "activated-awaiting-full-verification"
    }
    prepared = copy.deepcopy(installer.docs)
    effects = []

    def verify_active(selected):
        raise Refusal("Activated adapter inputs drifted")

    def restore_disabled(selected):
        assert selected.docs == prepared
        effects.append("restore-disabled")
        selected.receipt["adapter_stage"]["state"] = "disabled-restored"

    monkeypatch.setattr(adapter_staging, "verify_active", verify_active)
    monkeypatch.setattr(adapter_staging, "restore_disabled", restore_disabled)
    with pytest.raises(Refusal, match="inputs drifted"):
        runtime_readiness.restore_activation(installer)
    assert effects == []
    installer.docs = copy.deepcopy(prepared)
    retain(installer)
    installer.recovery_journal = None
    RecoveryJournal(installer, installer.run_id).restore(installer.run_id)
    assert runtime_readiness.restore_activation(installer) is False
    assert effects == ["restore-disabled"]
    assert installer.receipt["adapter_stage"]["state"] == "disabled-restored"


@pytest.fixture
def verified_scoped(tmp_path, environment, release, monkeypatch):
    env = _cp_only_environment(environment)
    tmp_path.mkdir(exist_ok=True)
    tools = ExternalTools(env, release)
    installer = Installer(env, release, tmp_path, tools, control_plane_only=True)
    cluster = Cluster(installer.docs)
    tools.installer = installer
    tools.route = {
        "enabled": True,
        "installation_id": installer.owner,
        "namespace": env["namespace"],
    }
    calls = []

    def kube(*args, **kwargs):
        calls.append(args)
        if args[0] == "exec":
            response = tools.call(("kubectl", *args), **kwargs)
            if args[-1] == "readiness":
                deployed = cluster.objects[("Deployment", "superplane-api")]
                variables = {
                    item["name"]: item.get("value")
                    for item in deployed["spec"]["template"]["spec"]["containers"][0][
                        "env"
                    ]
                }
                payload = json.loads(response.stdout)
                payload["release_id"] = variables["SUPERPLANE_RELEASE_ID"]
                payload["source_revision"] = variables["SUPERPLANE_SOURCE_REVISION"]
                response.stdout = json.dumps(payload)
            return response
        return cluster.kube(*args, **kwargs)

    def http(url, headers=None, **kwargs):
        calls.append(("http", url, headers))
        response = tools.http(url, headers=headers, **kwargs)
        deployed = cluster.objects[("Deployment", "superplane-api")]
        if "X-Superplane-Release" in response.headers:
            response.headers["X-Superplane-Release"] = next(
                item["value"]
                for item in deployed["spec"]["template"]["spec"]["containers"][0]["env"]
                if item["name"] == "SUPERPLANE_RELEASE_ID"
            )
        return response

    installer.kube = kube
    installer.verify_deployment_identity = lambda: None
    installer.receipt["remote_lock"] = {"etag": "retained"}
    installer.receipt["migration"] = {"schema": release["schema"]["observed"]["head"]}
    monkeypatch.setattr("installation.runner.httpx.get", http)
    return installer, cluster, tools, calls


def test_controller_release_updates_retained_api_identity(verified_scoped):
    from installation.manifests import render
    from .test_release_fence import Store

    installer, cluster, _, _ = verified_scoped
    previous = copy.deepcopy(installer.lock)
    previous["source_revision"] = "f" * 40
    cluster.objects = Cluster(
        render(installer.env, previous, control_plane_only=True)
    ).objects
    old_api = copy.deepcopy(cluster.objects[("Deployment", "superplane-api")])
    with pytest.raises(Refusal, match="Running management API"):
        installer.private_services()
    store = Store()
    store.attach(installer)
    installer.begin_promotion(["controller", "domain"])
    installer.scoped_release(["controller"], "verified-user")
    current_api = cluster.objects[("Deployment", "superplane-api")]
    assert (
        current_api["spec"]["template"]["spec"]["containers"][0]["image"]
        == old_api["spec"]["template"]["spec"]["containers"][0]["image"]
    )
    assert set(installer.receipt["rollout_images"]) == {
        "superplane-api",
        "superplane-controller",
    }
    assert installer.receipt["verification"]["authenticated"] is True


def test_scoped_release_composes_private_and_public_auth_checks(
    verified_scoped, release
):
    installer, cluster, tools, calls = verified_scoped
    env = installer.env

    installer.scoped_release(["domain"], "verified-user")

    assert set(installer.receipt["rollout_images"]) == {
        "superplane-api",
        "superplane-controller",
        "superplane-platform-monitor",
        "skypilot-api",
    }
    for name, images in installer.receipt["rollout_images"].items():
        assert images == {
            container["name"]: container["image"]
            for doc in installer.docs
            if doc["kind"] == "Deployment" and doc["metadata"]["name"] == name
            for container in doc["spec"]["template"]["spec"]["containers"]
        }
        assert all("@sha256:" in image for image in images.values())
    assert installer.receipt["private_verification"]["skypilot_authenticated_health"]
    assert installer.receipt["private_verification"]["database"] == {
        "schema": env["database"]["schema"],
        "database": env["database"]["database"],
        "role": "domain-role",
        "revision": release["schema"]["observed"]["head"],
    }
    assert installer.receipt["verification"]["authenticated"] is True
    assert installer.receipt["verification"]["registered_workspaces"] == 0
    assert installer.receipt["verification"]["workspace_execution_ready"] is False
    assert any("--check" in call for call in calls)
    assert any("--check-database" in call for call in calls)
    assert any("/statusz" in str(call) for call in calls)
    assert any(
        call[0] == "http"
        and call[1].endswith("/orgs/current")
        and call[2] == {"Authorization": "Bearer verified-user"}
        for call in calls
    )
    assert any(
        call[0] == "http" and call[1].endswith("/workspaces") and call[2] == {}
        for call in calls
    )
    assert any(
        call[0] == "http"
        and call[1].endswith("/orgs/current")
        and call[2] == {"Authorization": "Bearer invalid"}
        for call in calls
    )
    assert not any(
        action in call
        for call in calls
        for action in ("create-workspace", "run", "allocate", "launch")
    )


def test_failed_private_health_does_not_claim_public_or_target_readiness(
    verified_scoped,
):
    installer, cluster, tools, calls = verified_scoped
    tools.failure = "private-health"

    with pytest.raises(Refusal, match="identity policy"):
        installer.scoped_release(["domain"], "verified-user")

    assert installer.receipt["status"] == "failed"
    assert installer.receipt["completed"] == ["rollout"]
    assert "verification" not in installer.receipt
    assert "private_verification" not in installer.receipt
    assert not [call for call in calls if call[0] == "http"]
    assert not [call for call in cluster.calls if call[0] == "delete"]
    assert not any("workspace" in str(call) or "gpu" in str(call) for call in calls)


@pytest.mark.parametrize("missing", ["workspace_cluster", "workspace_id", "cluster_id"])
def test_missing_full_release_target_refuses_before_cluster_effects(
    environment, release, missing
):
    del environment[missing]
    with pytest.raises(Refusal, match=missing):
        validate(environment, release)


def test_control_plane_release_without_target_records_incomplete_execution(
    verified_scoped,
):
    installer, cluster, tools, calls = verified_scoped
    installer.scoped_release(["domain"], "verified-user")

    assert installer.receipt["verification"]["workspace_execution_ready"] is False
    assert installer.receipt["private_verification"]["serving_workload_ready"] is False
    assert installer.receipt["verification"]["registered_workspaces"] == 0
    assert not any(
        effect in str(call)
        for call in calls
        for effect in ("create-workspace", "allocate", "launch")
    )
