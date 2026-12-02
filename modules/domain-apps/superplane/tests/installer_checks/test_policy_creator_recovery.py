import copy
import json

import pytest

from installation import policy_creator_recovery as recovery
from installation.config import LABEL, Refusal
from .test_private_service_egress import configured
from .test_paid_worker import native

__all__ = ["native"]


def failed_activation(native):
    env, release = configured(native)
    return {
        "environment": env,
        "release_lock": release,
        "stage": "adapter-disabled-compensation",
        "public_route_enabled": False,
        "temporary_preflight": {"cleanup_required": False},
        "completed": [
            "rollout",
            "adapter-stage-verification",
            "adapter-disabled-compensation",
        ],
        "adapter_stage": {
            "state": "disabled-restored",
            "binding": {
                "environment_sha256": recovery.digest(env),
                "release_id": recovery.digest(release),
            },
        },
    }


def test_completed_normal_installation_can_review_only_worker_pause(native):
    previous = failed_activation(native)
    before = copy.deepcopy(previous)
    boundary = recovery.recovery_boundary(previous)
    assert boundary["mode"] == "native-activation-flags-only"
    assert boundary["baseline"] == previous["release_lock"]["source_revision"]
    assert boundary["policy_names"] == []
    assert boundary["network_revision_sha256"] is None
    assert previous == before


@pytest.mark.parametrize(
    "fault",
    [
        "stage",
        "restoration",
        "rollout",
        "verification",
        "compensation",
        "worker-mode",
        "environment",
        "release",
        "binding",
    ],
)
def test_normal_pause_recovery_requires_completed_unchanged_installation(native, fault):
    previous = failed_activation(native)
    if fault == "stage":
        previous["stage"] = "rollout"
    elif fault == "restoration":
        previous["adapter_stage"]["state"] = "disabled-restore-pending"
    elif fault in {"rollout", "verification", "compensation"}:
        phase = {
            "rollout": "rollout",
            "verification": "adapter-stage-verification",
            "compensation": "adapter-disabled-compensation",
        }[fault]
        previous["completed"].remove(phase)
    elif fault == "worker-mode":
        previous["environment"]["paid_worker"]["mode"] = "other"
    elif fault == "environment":
        previous["environment"]["namespace"] = "another"
    elif fault == "release":
        previous["release_lock"]["source_revision"] = "another"
    else:
        previous["adapter_stage"].pop("binding")
    with pytest.raises(Refusal):
        recovery.recovery_boundary(previous)


def test_network_revision_still_requires_its_original_immutable_review(native):
    previous = failed_activation(native)
    review = {
        "environment_sha256": recovery.digest(previous["environment"]),
        "release_sha256": recovery.digest(previous["release_lock"]),
        "source": {"operator_source_revision": "original-operator"},
    }
    previous["network_configuration_revision"] = {
        "review": review,
        "review_sha256": recovery.digest(review),
    }
    boundary = recovery.recovery_boundary(previous)
    assert boundary["policy_names"] == sorted(recovery.NAMES)
    assert boundary["baseline"] == "original-operator"
    previous["network_configuration_revision"]["review"]["environment_sha256"] = (
        "changed"
    )
    with pytest.raises(Refusal):
        recovery.recovery_boundary(previous)


def test_pause_only_review_cannot_force_any_network_policy(monkeypatch):
    installer = object.__new__(recovery.PolicyCreatorRecoveryInstaller)
    installer.reviewed_uids = {}
    calls = []
    monkeypatch.setattr(
        recovery.Installer,
        "kube",
        lambda self, *args, **kwargs: calls.append(args),
    )
    for name in recovery.NAMES:
        installer.kube(
            "apply",
            "--server-side",
            data=json.dumps({"kind": "NetworkPolicy", "metadata": {"name": name}}),
        )
    assert calls == [("apply", "--server-side")] * len(recovery.NAMES)


def policies(native, name):
    env, _ = configured(native)
    old = copy.deepcopy(env)
    old["paid_worker"]["egress"].pop("interface_endpoints")
    current = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": name,
            "namespace": env["namespace"],
            "uid": "original",
            "resourceVersion": "123",
            "labels": {LABEL: "owner"},
            "managedFields": [
                {
                    "manager": "superplane-installer",
                    "operation": operation,
                    "fieldsV1": {
                        "f:spec": {"f:egress": {}},
                        "f:metadata": {
                            "f:annotations": {"f:" + recovery.ANNOTATION: {}}
                        },
                    },
                }
                for operation in ["Apply", "Update"]
            ],
        },
        "spec": {
            "podSelector": {"matchLabels": {"app": "worker"}},
            "policyTypes": ["Ingress", "Egress"],
            "egress": recovery.recipe(old, name),
        },
    }
    if name == "superplane-paid-worker-preparation-deny":
        current["spec"]["egress"] = []
        current["metadata"]["annotations"] = {
            recovery.ANNOTATION: json.dumps(recovery.recipe(old, name))
        }
    desired = copy.deepcopy(current)
    desired["metadata"].pop("managedFields")
    desired["spec"]["ingress"] = []
    if name == "superplane-paid-worker-preparation-deny":
        desired["metadata"]["annotations"][recovery.ANNOTATION] = json.dumps(
            recovery.recipe(env, name)
        )
    else:
        desired["spec"]["egress"] = recovery.recipe(env, name)
    return env, current, desired, {name: "original"}


@pytest.mark.parametrize("name", sorted(recovery.NAMES))
def test_only_installer_creator_conflict_gets_reviewed_transfer(native, name):
    env, current, desired, uids = policies(native, name)
    assert recovery.policy_args(env, "owner", desired, current, uids) == [
        "--force-conflicts"
    ]
    current["metadata"]["managedFields"] = current["metadata"]["managedFields"][:1]
    assert recovery.policy_args(env, "owner", desired, current, uids) == []


def test_unchanged_policy_and_other_resources_never_force(native):
    env, current, desired, uids = policies(native, "superplane-binding-check")
    desired["spec"]["egress"] = current["spec"]["egress"]
    assert recovery.policy_args(env, "owner", desired, current, uids) == []
    desired["kind"] = "Deployment"
    assert recovery.policy_args(env, "owner", desired, current, uids) == []


@pytest.mark.parametrize(
    "fault",
    [
        "foreign-manager",
        "missing-owner",
        "subresource",
        "uid",
        "resource-version",
        "reviewed-uid",
        "owner",
        "namespace",
        "selector",
        "ingress",
        "broad-egress",
        "unreviewed-old-egress",
        "types",
        "annotation",
        "labels",
        "deleting",
    ],
)
def test_unreviewed_changes_and_foreign_ownership_refuse(native, fault):
    env, current, desired, uids = policies(native, "superplane-binding-check")
    if fault == "foreign-manager":
        current["metadata"]["managedFields"][1]["manager"] = "another-controller"
    elif fault == "missing-owner":
        current["metadata"]["managedFields"] = []
    elif fault == "subresource":
        current["metadata"]["managedFields"][1]["subresource"] = "status"
    elif fault == "uid":
        desired["metadata"]["uid"] = "replaced"
    elif fault == "resource-version":
        desired["metadata"]["resourceVersion"] = "124"
    elif fault == "reviewed-uid":
        uids[desired["metadata"]["name"]] = "other"
    elif fault == "owner":
        current["metadata"]["labels"][LABEL] = "foreign"
    elif fault == "namespace":
        current["metadata"]["namespace"] = "foreign"
    elif fault == "selector":
        desired["spec"]["podSelector"] = {}
    elif fault == "ingress":
        desired["spec"]["ingress"] = [{}]
    elif fault == "broad-egress":
        desired["spec"]["egress"] = [{}]
    elif fault == "unreviewed-old-egress":
        current["spec"]["egress"] = [{}]
    elif fault == "types":
        desired["spec"]["policyTypes"] = ["Egress"]
    elif fault == "annotation":
        desired["metadata"]["annotations"] = {"other": "changed"}
    elif fault == "labels":
        desired["metadata"]["labels"]["new"] = "changed"
    elif fault == "deleting":
        current["metadata"]["deletionTimestamp"] = "now"
    with pytest.raises(Refusal):
        recovery.policy_args(env, "owner", desired, current, uids)


@pytest.mark.parametrize("active", [True, False])
def test_worker_activation_and_disabled_compensation_are_exact_recipes(native, active):
    name = "superplane-paid-worker-preparation-deny"
    env, current, desired, uids = policies(native, name)
    current["metadata"]["annotations"] = copy.deepcopy(
        desired["metadata"]["annotations"]
    )
    if active:
        desired["spec"]["egress"] = recovery.recipe(env, name)
    else:
        current["spec"]["egress"] = recovery.recipe(env, name)
    assert recovery.policy_args(env, "owner", desired, current, uids) == [
        "--force-conflicts"
    ]
    desired["metadata"]["annotations"][recovery.ANNOTATION] = json.dumps([{}])
    with pytest.raises(Refusal):
        recovery.policy_args(env, "owner", desired, current, uids)


def test_recipe_selection_matches_existing_worker_and_standalone_probe_renderers():
    from types import SimpleNamespace

    original = {"reviewed": "immutable"}
    discovered = {**original, "cluster_dns_ip": "172.20.0.10"}
    installer = SimpleNamespace(env=original, network_environment=discovered)
    assert (
        recovery.policy_environment(installer, "superplane-binding-check") is original
    )
    assert (
        recovery.policy_environment(installer, "superplane-network-probe") is original
    )
    assert (
        recovery.policy_environment(
            installer, "superplane-paid-worker-preparation-deny"
        )
        is discovered
    )


@pytest.mark.parametrize("active", [True, False])
def test_worker_runtime_rules_and_discovered_dns_annotation_keep_distinct_rendering(
    native, active
):
    name = "superplane-paid-worker-preparation-deny"
    env, current, desired, uids = policies(native, name)
    rendered = dict(env, cluster_dns_ip="172.20.0.10")
    annotation = json.dumps(recovery.recipe(rendered, name))
    current["metadata"]["annotations"][recovery.ANNOTATION] = annotation
    desired["metadata"]["annotations"][recovery.ANNOTATION] = annotation
    if active:
        desired["spec"]["egress"] = recovery.recipe(env, name)
    else:
        current["spec"]["egress"] = recovery.recipe(env, name)
    # Real worker egress has already passed from CREATE to Apply ownership.
    current["metadata"]["managedFields"] = current["metadata"]["managedFields"][:1]
    assert (
        recovery.policy_args(rendered, "owner", desired, current, uids, runtime_env=env)
        == []
    )
    desired["spec"]["egress"] = recovery.recipe(
        dict(env, cluster_dns_ip="172.20.0.99"), name
    )
    with pytest.raises(Refusal):
        recovery.policy_args(rendered, "owner", desired, current, uids, runtime_env=env)


def paused_job():
    from installation.config import digest

    current = {
        "kind": "ScaledJob",
        "metadata": {
            "name": "superplane-paid-worker",
            "namespace": "superplane",
            "uid": "worker-uid",
            "resourceVersion": "10",
            "labels": {LABEL: "owner"},
            "annotations": {recovery.PAUSED: "true", "other": "retained"},
            "managedFields": [
                {
                    "manager": "superplane-installer",
                    "operation": operation,
                    "fieldsV1": {
                        "f:metadata": {"f:annotations": {"f:" + recovery.PAUSED: {}}}
                    },
                }
                for operation in ["Apply", "Update"]
            ],
        },
        "spec": {
            "maxReplicaCount": 1,
            "jobTargetRef": {
                "template": {"spec": {"containers": [{"image": "reviewed"}]}}
            },
        },
    }
    desired = copy.deepcopy(current)
    desired["metadata"].pop("managedFields")
    desired["metadata"]["annotations"][recovery.PAUSED] = "false"
    reviewed = {
        "uid": "worker-uid",
        "spec_sha256": digest(current["spec"]),
        "desired_spec_sha256": digest(desired["spec"]),
    }
    return current, desired, reviewed


def test_pause_transfer_needs_verified_activation_and_preserves_entire_spec():
    current, desired, reviewed = paused_job()
    assert recovery.scaled_job_args(
        "owner", "superplane", desired, current, reviewed, "adapter-activation", True
    ) == ["--force-conflicts"]
    current["metadata"]["managedFields"] = current["metadata"]["managedFields"][:1]
    assert (
        recovery.scaled_job_args(
            "owner",
            "superplane",
            desired,
            current,
            reviewed,
            "adapter-activation",
            True,
        )
        == []
    )
    desired["metadata"]["annotations"][recovery.PAUSED] = "true"
    assert (
        recovery.scaled_job_args(
            "owner", "superplane", desired, current, reviewed, "foundations", False
        )
        == []
    )


@pytest.mark.parametrize(
    "fault",
    [
        "unprepared",
        "stage",
        "foreign-manager",
        "missing-owner",
        "uid",
        "version",
        "namespace",
        "owner",
        "replicas",
        "image",
        "annotation",
        "labels",
        "deleting",
    ],
)
def test_pause_recovery_cannot_escape_exact_activation_flag(fault):
    current, desired, reviewed = paused_job()
    stage, ready = "adapter-activation", True
    if fault == "unprepared":
        ready = False
    elif fault == "stage":
        stage = "foundations"
    elif fault == "foreign-manager":
        current["metadata"]["managedFields"][1]["manager"] = "another-operator"
    elif fault == "missing-owner":
        current["metadata"]["managedFields"] = []
    elif fault == "uid":
        current["metadata"]["uid"] = "replaced"
    elif fault == "version":
        desired["metadata"]["resourceVersion"] = "11"
    elif fault == "namespace":
        desired["metadata"]["namespace"] = "another"
    elif fault == "owner":
        current["metadata"]["labels"][LABEL] = "foreign"
    elif fault == "replicas":
        desired["spec"]["maxReplicaCount"] = 4
    elif fault == "image":
        current["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0][
            "image"
        ] = "foreign"
    elif fault == "annotation":
        desired["metadata"]["annotations"]["other"] = "changed"
    elif fault == "labels":
        desired["metadata"]["labels"]["new"] = "changed"
    elif fault == "deleting":
        current["metadata"]["deletionTimestamp"] = "now"
    with pytest.raises(Refusal):
        recovery.scaled_job_args(
            "owner", "superplane", desired, current, reviewed, stage, ready
        )


def test_disabled_compensation_may_restore_only_pause_flag():
    current, desired, reviewed = paused_job()
    current["metadata"]["annotations"][recovery.PAUSED] = "false"
    desired["metadata"]["annotations"][recovery.PAUSED] = "true"
    assert recovery.scaled_job_args(
        "owner",
        "superplane",
        desired,
        current,
        reviewed,
        "adapter-disabled-compensation",
        False,
    ) == ["--force-conflicts"]


def test_cleaned_interrupted_preflight_preserves_genuine_compensation_history(native):
    previous = failed_activation(native)
    previous["completed"].extend(["target", "management_network_policy"])
    previous["stage"] = "images"
    before = copy.deepcopy(previous)
    assert recovery.recovery_boundary(previous)["policy_names"] == []
    assert previous == before


@pytest.mark.parametrize(
    "fault",
    [
        "infrastructure",
        "adapter-activation",
        "unknown-stage",
        "foreign-history",
        "lock",
        "lock-attempt",
        "public-route",
        "cleanup",
        "missing-cleanup",
    ],
)
def test_preflight_suffix_cannot_hide_effects_or_incomplete_cleanup(native, fault):
    previous = failed_activation(native)
    previous["stage"] = "images"
    previous["completed"].append("target")
    if fault in {"infrastructure", "adapter-activation"}:
        previous["completed"].append(fault)
    elif fault == "unknown-stage":
        previous["stage"] = "unknown"
    elif fault == "foreign-history":
        previous["completed"].append("unreviewed")
    elif fault == "lock":
        previous["remote_lock"] = {"held": True}
    elif fault == "lock-attempt":
        previous["lock_attempt"] = {"pending": True}
    elif fault == "public-route":
        previous["public_route_enabled"] = True
    elif fault == "cleanup":
        previous["temporary_preflight"]["cleanup_required"] = True
    else:
        previous.pop("temporary_preflight")
    with pytest.raises(Refusal):
        recovery.recovery_boundary(previous)


def disabled_api():
    path = [
        "f:spec",
        "f:template",
        "f:spec",
        "f:containers",
        'k:{"name":"superplane-api"}',
        "f:env",
        'k:{"name":"SUPERPLANE_OPERATION_DISPATCH_ENABLED"}',
        "f:value",
    ]
    fields = {}
    node = fields
    for part in path:
        node[part] = {}
        node = node[part]
    current = {
        "kind": "Deployment",
        "metadata": {
            "name": "superplane-api",
            "namespace": "superplane",
            "uid": "api-uid",
            "resourceVersion": "11",
            "labels": {LABEL: "owner"},
            "annotations": {"keep": "same"},
            "managedFields": [
                {
                    "manager": "superplane-installer",
                    "operation": "Update",
                    "fieldsV1": fields,
                }
            ],
        },
        "spec": {
            "replicas": 2,
            "template": {
                "metadata": {
                    "annotations": {"adp.aws-e.io/secret-versions": "original"}
                },
                "spec": {
                    "containers": [
                        {
                            "name": "superplane-api",
                            "image": "reviewed",
                            "env": [
                                {"name": recovery.DISPATCH, "value": "false"},
                                {"name": recovery.MANAGEMENT, "value": "true"},
                                {"name": "OTHER", "value": "unchanged"},
                            ],
                        }
                    ]
                },
            },
        },
    }
    current["spec"]["template"]["spec"]["containers"].append(
        {"name": "transport-sidecar", "image": "retained"}
    )
    desired = copy.deepcopy(current)
    desired["metadata"].pop("managedFields")
    recovery.api_flag(desired, recovery.DISPATCH)["value"] = "true"
    recovery.api_flag(desired, recovery.MANAGEMENT)["value"] = "false"
    reviewed = {
        "uid": "api-uid",
        "spec_sha256": recovery.digest(recovery.api_spec(current)),
        "desired_spec_sha256": recovery.digest(recovery.api_spec(desired)),
    }
    return current, desired, reviewed


def test_read_only_review_never_overwrites_stopped_receipt(monkeypatch):
    installer = object.__new__(recovery.PolicyCreatorRecoveryInstaller)
    installer.review_only = True
    writes = []
    monkeypatch.setattr(recovery.Installer, "save", lambda self: writes.append("saved"))
    installer.save()
    assert writes == []
    installer.review_only = False
    installer.save()
    assert writes == ["saved"]


def test_api_dispatch_transfer_preserves_reviewed_spec_and_normal_compensation():
    current, desired, reviewed = disabled_api()
    assert recovery.api_dispatch_args(
        "owner",
        "superplane",
        desired,
        current,
        reviewed,
        "adapter-activation",
        True,
    ) == ["--force-conflicts"]
    active = copy.deepcopy(desired)
    active["metadata"]["managedFields"] = current["metadata"]["managedFields"]
    assert recovery.api_dispatch_args(
        "owner",
        "superplane",
        current,
        active,
        reviewed,
        "adapter-disabled-compensation",
        False,
    ) == ["--force-conflicts"]
    current["metadata"]["managedFields"][0]["operation"] = "Apply"
    assert (
        recovery.api_dispatch_args(
            "owner",
            "superplane",
            desired,
            current,
            reviewed,
            "adapter-activation",
            True,
        )
        == []
    )


@pytest.mark.parametrize(
    "fault",
    [
        "unprepared",
        "stage",
        "foreign-manager",
        "missing-owner",
        "subresource",
        "uid",
        "version",
        "namespace",
        "owner",
        "replicas",
        "image",
        "env",
        "secret-version",
        "annotation",
        "deleting",
        "current-spec",
        "management",
    ],
)
def test_api_recovery_refuses_unreviewed_changes(fault):
    current, desired, reviewed = disabled_api()
    stage, executable = "adapter-activation", True
    if fault == "unprepared":
        executable = False
    elif fault == "stage":
        stage = "rollout"
    elif fault == "foreign-manager":
        current["metadata"]["managedFields"][0]["manager"] = "foreign"
    elif fault == "missing-owner":
        current["metadata"]["managedFields"] = []
    elif fault == "subresource":
        current["metadata"]["managedFields"][0]["subresource"] = "status"
    elif fault == "uid":
        current["metadata"]["uid"] = "replaced"
    elif fault == "version":
        desired["metadata"]["resourceVersion"] = "12"
    elif fault == "namespace":
        desired["metadata"]["namespace"] = "other"
    elif fault == "owner":
        current["metadata"]["labels"][LABEL] = "other"
    elif fault == "replicas":
        desired["spec"]["replicas"] = 3
    elif fault == "current-spec":
        current["spec"]["replicas"] = 3
    elif fault == "image":
        desired["spec"]["template"]["spec"]["containers"][0]["image"] = "foreign"
    elif fault == "env":
        desired["spec"]["template"]["spec"]["containers"][0]["env"][2]["value"] = (
            "changed"
        )
    elif fault == "secret-version":
        desired["spec"]["template"]["metadata"]["annotations"][
            "adp.aws-e.io/secret-versions"
        ] = "new"
    elif fault == "annotation":
        desired["metadata"]["annotations"]["keep"] = "changed"
    elif fault == "deleting":
        current["metadata"]["deletionTimestamp"] = "now"
    else:
        recovery.api_flag(desired, recovery.MANAGEMENT)["value"] = "true"
    with pytest.raises(Refusal):
        recovery.api_dispatch_args(
            "owner",
            "superplane",
            desired,
            current,
            reviewed,
            stage,
            executable,
        )


@pytest.mark.parametrize(
    "fault", [None, "other-conflict", "changed-server-spec", "missing-proof"]
)
def test_api_force_requires_executable_proof_and_unforced_server_dry_run(
    monkeypatch, fault
):
    from installation import lifecycle_worker
    import yaml

    current, desired, reviewed = disabled_api()
    installer = object.__new__(recovery.PolicyCreatorRecoveryInstaller)
    installer.env = {"namespace": "superplane"}
    installer.owner = "owner"
    installer.reviewed_api = reviewed
    installer.receipt = {
        "stage": "adapter-activation",
        "adapter_stage": {
            "native_executable_proof": {"from": "actual-native-proof"},
        },
    }
    calls, proofs = [], []
    installer.json = lambda result: result
    installer.save = lambda: None

    def validate(installer, proof, state):
        proofs.append((proof, state))
        if fault == "missing-proof":
            raise Refusal("missing executable proof")

    monkeypatch.setattr(lifecycle_worker, "validate_proof", validate)

    def kube(self, *args, data=None, **kwargs):
        calls.append(args)
        if args[0] == "get":
            return copy.deepcopy(current)
        if "--dry-run=server" in args:
            assert "--force-conflicts" not in args
            held = yaml.safe_load(data)
            assert recovery.api_flag(held, recovery.DISPATCH)["value"] == "false"
            assert recovery.api_flag(held, recovery.MANAGEMENT)["value"] == "false"
            if fault == "other-conflict":
                raise Refusal("other field conflict")
            if fault == "changed-server-spec":
                held["spec"]["replicas"] = 3
            return held
        assert "--force-conflicts" in args
        return desired

    monkeypatch.setattr(recovery.Installer, "kube", kube)
    if fault:
        with pytest.raises(Refusal):
            installer.kube("apply", "--server-side", data=json.dumps(desired))
        assert not any("--force-conflicts" in args for args in calls)
    else:
        assert (
            installer.kube("apply", "--server-side", data=json.dumps(desired))
            == desired
        )
        assert len(installer.receipt["api_dispatch_creator_transfers"]) == 1
    assert proofs == [({"from": "actual-native-proof"}, "executable")] * (
        2 if fault is None else 1
    )
