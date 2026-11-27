from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from installation.bootstrap_observer import KIND, network_policy, render, reviewed
from installation.config import LABEL, Refusal, digest


def inputs():
    worker = {
        "kind": "ScaledJob",
        "metadata": {
            "name": "superplane-paid-worker",
            "namespace": "superplane",
            "labels": {LABEL: "owner"},
            "annotations": {"autoscaling.keda.sh/paused": "true"},
        },
        "spec": {
            "jobTargetRef": {
                "template": {
                    "metadata": {"labels": {"app": "worker"}},
                    "spec": {
                        "serviceAccountName": "original-worker",
                        "containers": [
                            {
                                "name": "paid-worker",
                                "image": "repo@sha256:" + "a" * 64,
                                "env": [],
                                "volumeMounts": [
                                    {"name": "state", "mountPath": "/run/state"}
                                ],
                            }
                        ],
                        "volumes": [
                            {
                                "name": "state",
                                "persistentVolumeClaim": {"claimName": "retained"},
                            }
                        ],
                    },
                }
            }
        },
    }
    selector = {
        k: k for k in ("operation_id", "org_id", "workspace_id", "job_id", "attempt_id")
    }
    dispatch = {
        **selector,
        "selector": selector,
        "mode": "recovery",
        "domain": "superplane",
        "status": "pending",
        "observation_only": True,
        "source_fence": 11,
        "source_version": 6,
        "not_after": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
    }
    return worker, dispatch


def network_environment():
    return {
        "namespace": "superplane",
        "paid_worker": {
            "mode": "native-lifecycle",
            "egress": {
                "mode": "public-https",
                "database": {"cidr": "10.0.11.13/32", "port": 5432},
            },
        },
        "api_adapters": {
            "vault": {
                "transport": {
                    "namespace": "adp-gateway",
                    "selector": {"app": "bedrockgateway"},
                    "port": 80,
                    "target_port": 8080,
                }
            }
        },
    }


def test_observer_preserves_entrypoint_network_identity_and_paused_runtime():
    worker, dispatch = inputs()
    before = deepcopy(worker)
    job = render(worker, dispatch, "owner", "a" * 24)
    pod = job["spec"]["template"]["spec"]
    assert worker == before
    assert pod["serviceAccountName"] == "original-worker"
    assert job["spec"]["template"]["metadata"]["labels"]["app"] == "worker"
    assert not pod["containers"][0].get("command") and not pod["containers"][0].get(
        "args"
    )
    assert pod["containers"][0]["volumeMounts"][0]["readOnly"] is True
    assert json.loads(pod["containers"][0]["env"][-1]["value"]) == dispatch["selector"]
    assert (
        job["spec"]["backoffLimit"] == 0 and job["spec"]["activeDeadlineSeconds"] == 600
    )


@pytest.mark.parametrize(
    "change", ["command", "identity", "execution", "expiry", "unpause", "extra"]
)
def test_changed_or_unbounded_observer_refused(change):
    worker, dispatch = inputs()
    if change == "command":
        worker["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0][
            "command"
        ] = ["shell"]
    if change == "identity":
        worker["metadata"]["labels"][LABEL] = "foreign"
    if change == "execution":
        dispatch["mode"] = "execution"
    if change == "expiry":
        dispatch["not_after"] = "2020-01-01T00:00:00+00:00"
    if change == "unpause":
        worker["metadata"]["annotations"]["autoscaling.keda.sh/paused"] = "false"
    if change == "extra":
        dispatch["selector"]["new_authority"] = "admin"
    with pytest.raises(Refusal):
        render(worker, dispatch, "owner", "a" * 24)


def test_even_rehashed_saved_plan_cannot_change_job_role_or_entrypoint():
    worker, dispatch = inputs()
    i = SimpleNamespace(
        owner="owner", release="release", network_environment=network_environment()
    )
    value = {
        "kind": KIND,
        "installation_id": "owner",
        "release_id": "release",
        "attempt": "a" * 24,
        "dispatch": dispatch,
        "before": [{}, worker],
        "job": render(worker, dispatch, "owner", "a" * 24),
    }
    value["network_policy"] = network_policy(i, value["job"])
    reviewed(i, value, digest(value))
    for field, replacement in [("serviceAccountName", "admin"), ("hostNetwork", True)]:
        changed = deepcopy(value)
        changed["job"]["spec"]["template"]["spec"][field] = replacement
        with pytest.raises(Refusal):
            reviewed(i, changed, digest(changed))


def test_teardown_requires_terminal_original_uid_and_never_replays(
    monkeypatch, tmp_path
):
    from installation import bootstrap_observer as native

    calls = []
    i = SimpleNamespace(
        directory=tmp_path,
        env={"namespace": "superplane"},
        receipt={"remote_lock": {"etag": "held"}},
        kube=lambda *args, **kw: calls.append((args, kw)),
    )
    job = {
        "metadata": {
            "name": "original-observer",
            "uid": "original-uid",
            "resourceVersion": "17",
        }
    }
    terminal = {"terminal": False}
    monkeypatch.setattr(native, "observe", lambda *a: (terminal, job))
    monkeypatch.setattr(native, "objects", lambda *a: [])
    monkeypatch.setattr(native, "paused", lambda *a: None)
    monkeypatch.setattr(native, "_remove_network", lambda *a: None)
    monkeypatch.setattr(
        native, "verify_absence", lambda *a: {"observer_job_absent": True}
    )
    value = {"before": [], "job": job}
    with pytest.raises(Refusal, match="running Job"):
        native.teardown(i, value)
    assert not calls
    terminal["terminal"] = True
    assert native.teardown(i, value)["observer_job_absent"] is True
    args, kwargs = calls[0]
    assert args[:2] == ("delete", "--raw")
    options = json.loads(kwargs["data"])
    assert options["preconditions"] == {"uid": "original-uid", "resourceVersion": "17"}
    assert options["propagationPolicy"] == "Foreground"
    with pytest.raises(Refusal, match="previous deletion"):
        native.teardown(i, value)
    assert len(calls) == 1


def test_observer_egress_selects_only_its_attempt_and_reuses_reviewed_rules():
    from installation.native_egress import rules

    worker, dispatch = inputs()
    i = SimpleNamespace(owner="owner", network_environment=network_environment())
    job = render(worker, dispatch, "owner", "a" * 24)
    policy = network_policy(i, job)
    selectors = policy["spec"]["podSelector"]["matchLabels"]
    labels = job["spec"]["template"]["metadata"]["labels"]
    assert all(labels.get(k) == v for k, v in selectors.items())
    ordinary = worker["spec"]["jobTargetRef"]["template"]["metadata"]["labels"]
    assert not all(ordinary.get(k) == v for k, v in selectors.items())
    other = render(worker, dispatch, "owner", "b" * 24)
    assert not all(
        other["spec"]["template"]["metadata"]["labels"].get(k) == v
        for k, v in selectors.items()
    )
    assert policy["spec"]["policyTypes"] == ["Egress"]
    assert policy["spec"]["egress"] == rules(i.network_environment)
    assert policy["metadata"]["namespace"] == job["metadata"]["namespace"]


@pytest.mark.parametrize("change", ["selector", "port", "namespace", "legacy"])
def test_rehashed_network_scope_change_is_refused(change):
    worker, dispatch = inputs()
    i = SimpleNamespace(
        owner="owner", release="release", network_environment=network_environment()
    )
    job = render(worker, dispatch, "owner", "a" * 24)
    value = {
        "kind": KIND,
        "installation_id": "owner",
        "release_id": "release",
        "attempt": "a" * 24,
        "dispatch": dispatch,
        "before": [{}, worker],
        "job": job,
        "network_policy": network_policy(i, job),
    }
    if change == "selector":
        value["network_policy"]["spec"]["podSelector"] = {}
    elif change == "port":
        value["network_policy"]["spec"]["egress"][0]["ports"] = [{"port": 22}]
    elif change == "namespace":
        value["network_policy"]["metadata"]["namespace"] = "foreign"
    else:
        value["kind"] = "bounded-bootstrap-observer-job-v1"
    with pytest.raises(Refusal):
        reviewed(i, value, digest(value))


def fixture_installer(monkeypatch, tmp_path, *, fail_create=None, lose_response=False):
    from installation import bootstrap_observer as native

    worker, dispatch = inputs()
    current = [{}, worker]
    objects = {}
    events = []
    i = SimpleNamespace(
        owner="owner",
        release="release",
        directory=tmp_path,
        network_environment=network_environment(),
        env={"namespace": "superplane"},
        receipt={"remote_lock": {"etag": "held"}},
        verify_deployment_identity=lambda: None,
        save=lambda: None,
        json=lambda value: value,
    )
    job = render(worker, dispatch, "owner", "a" * 24)
    value = {
        "kind": KIND,
        "installation_id": "owner",
        "release_id": "release",
        "attempt": "a" * 24,
        "dispatch": dispatch,
        "before": current,
        "job": job,
        "network_policy": network_policy(i, job),
    }
    i.existing = lambda reference: deepcopy(objects.get(reference["kind"]))

    def kube(*args, **kwargs):
        if args[0] == "get":
            return {
                "items": [deepcopy(objects["Job"])]
                if args[1] == "jobs" and "Job" in objects
                else []
            }
        if args[0] == "create":
            doc = json.loads(kwargs["data"])
            events.append(("create", doc["kind"]))
            if fail_create == doc["kind"] and not lose_response:
                raise TimeoutError("creation outcome uncertain")
            doc["metadata"].update(uid=doc["kind"] + "-uid", resourceVersion="17")
            objects[doc["kind"]] = doc
            if fail_create == doc["kind"]:
                raise TimeoutError("creation response lost after persistence")
            return deepcopy(doc)
        assert args[:2] == ("delete", "--raw")
        kind = "NetworkPolicy" if "/networkpolicies/" in args[2] else "Job"
        options = json.loads(kwargs["data"])
        assert options["preconditions"] == {
            "uid": objects[kind]["metadata"]["uid"],
            "resourceVersion": "17",
        }
        events.append(("delete", kind))
        objects.pop(kind)
        return {}

    i.kube = kube
    monkeypatch.setattr(native, "objects", lambda _: current)
    monkeypatch.setattr(native, "paused", lambda *args: None)
    monkeypatch.setattr(native, "payload", lambda value: value)
    return i, value, objects, events


def test_network_precedes_job_and_both_original_uids_are_removed(monkeypatch, tmp_path):
    from installation import bootstrap_observer as native

    i, value, objects, events = fixture_installer(monkeypatch, tmp_path)
    native.apply(i, value, digest(value))
    assert events == [("create", "NetworkPolicy"), ("create", "Job")]
    terminal = {"terminal": False}
    monkeypatch.setattr(
        native, "observe", lambda *args: (terminal, deepcopy(objects["Job"]))
    )
    with pytest.raises(Refusal, match="running Job"):
        native.teardown(i, value)
    assert len(events) == 2
    terminal["terminal"] = True
    result = native.teardown(i, value)
    assert result["observer_network_policy_absent"]
    assert events[-2:] == [("delete", "NetworkPolicy"), ("delete", "Job")]
    assert not objects


def test_failed_job_create_removes_only_recorded_network_without_replay(
    monkeypatch, tmp_path
):
    from installation import bootstrap_observer as native

    i, value, objects, events = fixture_installer(
        monkeypatch, tmp_path, fail_create="Job"
    )
    with pytest.raises(TimeoutError):
        native.apply(i, value, digest(value))
    with pytest.raises(Refusal, match="previous create"):
        native.apply(i, value, digest(value))
    assert len(events) == 2
    assert native.abandon_uncreated_job(i, value)["observer_network_policy_absent"]
    assert events[-1] == ("delete", "NetworkPolicy") and not objects
    native.abandon_uncreated_job(i, value)
    assert len(events) == 3


def test_uncertain_network_create_never_starts_or_replays_job(monkeypatch, tmp_path):
    from installation import bootstrap_observer as native

    i, value, _, events = fixture_installer(
        monkeypatch, tmp_path, fail_create="NetworkPolicy"
    )
    with pytest.raises(TimeoutError):
        native.apply(i, value, digest(value))
    with pytest.raises(Refusal, match="previous observer network"):
        native.apply(i, value, digest(value))
    assert events == [("create", "NetworkPolicy")]
    assert native.abandon_uncreated_job(i, value)["observer_network_policy_absent"]
    assert events == [("create", "NetworkPolicy")]


def test_persisted_network_with_lost_response_is_reconciled_only_for_removal(
    monkeypatch, tmp_path
):
    from installation import bootstrap_observer as native

    i, value, objects, events = fixture_installer(
        monkeypatch, tmp_path, fail_create="NetworkPolicy", lose_response=True
    )
    with pytest.raises(TimeoutError):
        native.apply(i, value, digest(value))
    assert "bootstrap_observer_network" not in i.receipt
    assert set(objects) == {"NetworkPolicy"}
    assert native.abandon_uncreated_job(i, value)["observer_network_policy_absent"]
    assert i.receipt["bootstrap_observer_network"]["teardown_only"]
    assert events == [("create", "NetworkPolicy"), ("delete", "NetworkPolicy")]
    with pytest.raises(Refusal, match="previous observer network"):
        native.apply(i, value, digest(value))
    assert not objects


@pytest.mark.parametrize("change", ["scope", "intent", "captured_uid", "job"])
def test_lost_network_response_refuses_drift_or_live_job(monkeypatch, tmp_path, change):
    from installation import bootstrap_observer as native

    i, value, objects, events = fixture_installer(
        monkeypatch, tmp_path, fail_create="NetworkPolicy", lose_response=True
    )
    with pytest.raises(TimeoutError):
        native.apply(i, value, digest(value))
    if change == "scope":
        objects["NetworkPolicy"]["spec"]["egress"] = []
    elif change == "intent":
        (tmp_path / "bootstrap-observer-network-create-intent.json").write_text("{}")
    elif change == "captured_uid":
        (tmp_path / "bootstrap-observer-network-created.json").write_text(
            json.dumps({"metadata": {"uid": "different-original"}})
        )
    else:
        objects["Job"] = deepcopy(value["job"])
    with pytest.raises(Refusal):
        native.abandon_uncreated_job(i, value)
    assert events == [("create", "NetworkPolicy")]


@pytest.mark.parametrize("change", ["uid", "scope"])
def test_network_replacement_or_scope_drift_retains_job_and_lock(
    monkeypatch, tmp_path, change
):
    from installation import bootstrap_observer as native

    i, value, objects, events = fixture_installer(monkeypatch, tmp_path)
    native.apply(i, value, digest(value))
    monkeypatch.setattr(
        native, "observe", lambda *args: ({"terminal": True}, deepcopy(objects["Job"]))
    )
    if change == "uid":
        objects["NetworkPolicy"]["metadata"]["uid"] = "replacement"
    else:
        objects["NetworkPolicy"]["spec"]["egress"] = []
    with pytest.raises(Refusal, match="replaced or changed"):
        native.teardown(i, value)
    assert len(events) == 2 and i.receipt["remote_lock"]


def test_known_job_write_intent_refuses_before_any_network_create(
    monkeypatch, tmp_path
):
    from installation import bootstrap_observer as native

    i, value, _, events = fixture_installer(monkeypatch, tmp_path)
    (tmp_path / "bootstrap-observer-create-intent.json").write_text("{}")
    with pytest.raises(Refusal, match="previous create"):
        native.apply(i, value, digest(value))
    assert not events


@pytest.mark.parametrize(
    "kind", ["cancelled-registered-controller", "failed-aws-prejoin"]
)
def test_cancelled_controller_observer_preserves_worker_without_lifecycle_mount(kind):
    worker, dispatch = inputs()
    container = worker["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]
    container["env"] = [
        {"name": "SUPERPLANE_PAID_WORKER_MODE", "value": "native-controller"}
    ]
    container["volumeMounts"] = [
        {"name": "policy", "mountPath": "/run/policy", "readOnly": True}
    ]
    dispatch["observer_kind"] = kind
    before = deepcopy(worker)
    rendered = render(worker, dispatch, "owner", "a" * 24)["spec"]["template"]["spec"]
    assert worker == before
    assert rendered["serviceAccountName"] == "original-worker"
    actual = rendered["containers"][0]
    assert actual["image"] == container["image"]
    assert actual["volumeMounts"] == container["volumeMounts"]
    assert not actual.get("command") and not actual.get("args")
    for mode in (
        [],
        [{"name": "SUPERPLANE_PAID_WORKER_MODE", "value": "native-lifecycle"}],
        container["env"] * 2,
    ):
        container["env"] = mode
        with pytest.raises(Refusal):
            render(worker, dispatch, "owner", "a" * 24)
    worker = before
    dispatch.pop("observer_kind")
    with pytest.raises(Refusal):
        render(worker, dispatch, "owner", "a" * 24)


@pytest.mark.parametrize(
    "kind", ["cancelled-registered-controller", "failed-aws-prejoin"]
)
def test_controller_observer_accepts_native_installed_structure_and_preserves_sidecar(
    kind,
):
    import yaml
    from installation.config import MODULE

    worker, dispatch = inputs()
    template = yaml.safe_load((MODULE / "executor/deploy/paid-worker.yaml").read_text())
    worker["spec"]["jobTargetRef"] = template["spec"]["jobTargetRef"]
    pod = worker["spec"]["jobTargetRef"]["template"]["spec"]
    worker["spec"]["jobTargetRef"]["template"]["metadata"]["labels"] = {"app": "worker"}
    primary = pod["containers"][0]
    primary["image"] = "worker@sha256:" + "b" * 64
    primary["env"] = [
        e for e in primary["env"] if not e["name"].startswith("SUPERPLANE_LIFECYCLE_")
    ]
    primary["env"].append(
        {"name": "SUPERPLANE_PAID_WORKER_MODE", "value": "native-controller"}
    )
    primary["volumeMounts"] = [
        m for m in primary["volumeMounts"] if m["name"] not in {"state", "policy"}
    ]
    pod["initContainers"][0]["image"] = "controller@sha256:" + "c" * 64
    dispatch["observer_kind"] = kind
    original = deepcopy(worker)
    rendered = render(worker, dispatch, "owner", "a" * 24)["spec"]["template"]["spec"]
    assert worker == original
    assert rendered["initContainers"] == pod["initContainers"]
    assert rendered["containers"][0]["volumeMounts"] == primary["volumeMounts"]
    for change in ("command", "mount", "extra", "lifecycle"):
        changed, receipt = deepcopy(worker), deepcopy(dispatch)
        sidecar = changed["spec"]["jobTargetRef"]["template"]["spec"]["initContainers"][
            0
        ]
        if change == "command":
            sidecar["command"] = ["shell"]
        elif change == "mount":
            sidecar["volumeMounts"].append(
                {"name": "private", "mountPath": "/run/private"}
            )
        elif change == "extra":
            changed["spec"]["jobTargetRef"]["template"]["spec"][
                "initContainers"
            ].append(deepcopy(sidecar))
        else:
            receipt.pop("observer_kind")
        with pytest.raises(Refusal):
            render(changed, receipt, "owner", "a" * 24)
