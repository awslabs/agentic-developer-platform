"""Automatic worker startup keeps admission tied to installed readiness and ownership."""

import copy
import importlib.util
import json
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location(
    "worker_installation_under_test", SCRIPTS / "worker_installation.py"
)
installation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installation)
ACCOUNT = "123456789012"
SOURCE = "a" * 40
WORKER = (
    f"{ACCOUNT}.dkr.ecr.us-east-1.amazonaws.com/adp-agent-runtime@sha256:" + "b" * 64
)
GATEWAY = f"{ACCOUNT}.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@sha256:" + "c" * 64


def owned_state(*, active=False, paused=True, prepared=True):
    return {
        "lineage": "owned-webhook-lineage",
        "serial": 95,
        "outputs": {
            "worker_security_rollout": {
                "value": {
                    "prepared": prepared,
                    "active": active,
                    "admission_paused": paused,
                    "legacy_admin_retired": active,
                    "service_account": "agent-authority-worker-sa"
                    if active
                    else "agent-scaledjob-sa",
                }
            },
            "release_configuration": {
                "value": {
                    "agent_authority_runtime_ready": active,
                    "agent_task_source_isolation_confirmed": False,
                }
            },
        },
        "resources": [
            {
                "mode": "managed",
                "type": "terraform_data",
                "name": "worker_security_rollout",
                "instances": [
                    {
                        "attributes": {
                            "input": {
                                "value": {
                                    "prepared": prepared,
                                    "active": active,
                                    "paused": paused,
                                },
                                "type": [
                                    "object",
                                    {
                                        "prepared": "bool",
                                        "active": "bool",
                                        "paused": "bool",
                                    },
                                ],
                            }
                        }
                    }
                ],
            }
        ],
    }


def live_job(*, active=False, paused=True):
    return {
        "metadata": {
            "name": "agent-scaledjob",
            "namespace": "adp-agents",
            "uid": "original-scaledjob",
            "resourceVersion": "123",
            "annotations": {installation.PAUSE: "true"} if paused else {},
        },
        "spec": {
            "jobTargetRef": {
                "template": {
                    "spec": {
                        "serviceAccountName": "agent-authority-worker-sa"
                        if active
                        else "agent-scaledjob-sa",
                    }
                }
            }
        },
        "status": {
            "conditions": [{"type": "Paused" if paused else "Ready", "status": "True"}]
        },
    }


@pytest.mark.parametrize(
    "active,paused,mode",
    [
        (False, True, "prepared"),
        (False, False, "serving"),
        (True, False, "serving"),
        (True, True, "maintenance"),
    ],
)
def test_original_state_and_live_identity_distinguish_automatic_from_operator_pause(
    active, paused, mode
):
    assert (
        installation.initial_mode(
            owned_state(active=active, paused=paused),
            live_job(active=active, paused=paused),
        )
        == mode
    )


@pytest.mark.parametrize(
    "change", ["carrier_missing", "carrier_wrong", "carrier_numeric", "extra_pause"]
)
def test_ambiguous_preparation_is_never_automatically_admitted(change):
    state, job = owned_state(), live_job()
    if change == "carrier_missing":
        state["resources"] = []
    elif change == "carrier_wrong":
        state["resources"][0]["instances"][0]["attributes"]["input"]["value"][
            "paused"
        ] = False
    elif change == "carrier_numeric":
        state["resources"][0]["instances"][0]["attributes"]["input"]["value"][
            "prepared"
        ] = 1
    else:
        job["metadata"]["annotations"]["autoscaling.keda.sh/paused-replicas"] = "0"
    assert installation.initial_mode(state, job) == "maintenance"


@pytest.mark.parametrize(
    "change",
    [
        "missing_lineage",
        "unknown_admission",
        "foreign_sa",
        "foreign_uid",
        "wrong_namespace",
    ],
)
def test_missing_or_mismatched_ownership_refuses(change):
    state, job = owned_state(), live_job()
    if change == "missing_lineage":
        state.pop("lineage")
    elif change == "unknown_admission":
        state["outputs"]["worker_security_rollout"]["value"]["admission_paused"] = (
            "true"
        )
    elif change == "foreign_sa":
        job["spec"]["jobTargetRef"]["template"]["spec"]["serviceAccountName"] = (
            "other-worker"
        )
    elif change == "foreign_uid":
        job["metadata"].pop("uid")
    else:
        job["metadata"]["namespace"] = "foreign"
    with pytest.raises(ValueError):
        installation.initial_mode(state, job)


@pytest.mark.parametrize("original_mode", ["serving", "fresh", "maintenance"])
def test_failed_admission_carries_original_intent_to_new_rc(startup, monkeypatch, original_mode):
    configure(startup)
    record = installation.read(startup.directory)
    record.update(phase="ready", initial_mode=original_mode)
    installation.save(startup.directory, record)
    # Admission reached canonical state before a later installer step failed.
    # Its live safety pause must not become a new operator maintenance decision.
    startup.state["snapshot"] = owned_state(active=True, paused=False)
    startup.state["job"] = live_job(active=True, paused=False)
    installation.fail_closed(startup.directory)
    intent = json.loads(startup.state["job"]["metadata"]["annotations"][installation.INSTALLATION])
    assert intent["initial_mode"] == original_mode
    assert intent["state_lineage"] == startup.state["snapshot"]["lineage"]
    assert intent["source_sha"] == SOURCE

    new_rc = startup.directory / "next-rc"
    new_rc.mkdir()
    (new_rc / "webhook-ingress-preflight.tfstate").write_text(json.dumps(startup.state["snapshot"]))
    prior_command = installation.workers.command
    monkeypatch.setattr(installation.workers, "command", lambda *args:
                        "d" * 40 if args[0] == "git" else prior_command(*args))
    resumed = installation.prepare(new_rc, ACCOUNT, "us-east-1", "dev")
    assert resumed["source_sha"] == "d" * 40
    assert resumed["initial_mode"] == original_mode
    assert resumed["state_lineage"] == record["state_lineage"]
    assert resumed["phase"] == "prepared"
    assert "worker_image" not in resumed and "checks" not in resumed


@pytest.mark.parametrize("change", ["lineage", "uid", "mode", "source", "no_pause", "extra_pause", "json"])
def test_interrupted_installation_annotation_requires_exact_ownership(change):
    state, job = owned_state(active=True, paused=False), live_job(active=True, paused=True)
    intent = dict(state_lineage=state["lineage"], scaledjob_uid=job["metadata"]["uid"],
                  initial_mode="serving", source_sha=SOURCE)
    if change == "lineage":
        intent["state_lineage"] = "foreign"
    elif change == "uid":
        intent["scaledjob_uid"] = "replacement"
    elif change == "mode":
        intent["initial_mode"] = "assumed-ready"
    elif change == "source":
        intent["source_sha"] = "mutable-tag"
    elif change == "no_pause":
        job["metadata"]["annotations"].clear()
    elif change == "extra_pause":
        job["metadata"]["annotations"]["autoscaling.keda.sh/paused-replicas"] = "0"
    job["metadata"]["annotations"][installation.INSTALLATION] = (
        "invalid-json" if change == "json" else json.dumps(intent)
    )
    with pytest.raises(ValueError):
        installation.initial_mode(state, job)


def test_new_release_can_finish_prior_protected_configuration_without_admitting_operator_pause():
    state, job = owned_state(active=True), live_job(active=True)
    state["outputs"]["release_configuration"]["value"][
        "agent_authority_runtime_ready"
    ] = False
    assert installation.initial_mode(state, job) == "prepared"
    state["outputs"]["release_configuration"]["value"][
        "agent_authority_runtime_ready"
    ] = True
    assert installation.initial_mode(state, job) == "maintenance"


@pytest.fixture
def startup(tmp_path, monkeypatch):
    monkeypatch.setattr(installation.internal_task_close, 'close', Mock())
    monkeypatch.setattr(installation.internal_tasks, 'drain', Mock())
    monkeypatch.setattr(
        socket.socket, "connect", lambda *args: pytest.fail("Unexpected network call")
    )
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: pytest.fail("Unexpected process")
    )
    monkeypatch.setattr(
        subprocess,
        "check_output",
        lambda *args, **kwargs: pytest.fail("Unexpected process"),
    )
    state = {
        "snapshot": owned_state(),
        "job": live_job(),
        "events": [],
        "source": SOURCE,
        "tick_enabled": True,
        "cluster_arn": f"arn:aws:eks:us-east-1:{ACCOUNT}:cluster/adp-dev-eks-cluster",
        "auth_mode": "API_AND_CONFIG_MAP",
        "access_entries": [],
        "aws_auth": {
            "mapRoles": json.dumps(
                [
                    {
                        "rolearn": f"arn:aws:iam::{ACCOUNT}:role/eks-node",
                        "groups": ["system:nodes"],
                    }
                ]
            )
        },
    }

    def aws(region, *args):
        state["events"].append(("aws", args[:2]))
        if args[:2] == ("sts", "get-caller-identity"):
            return {"Account": ACCOUNT}
        if args[:2] == ("ecr", "describe-images"):
            return {"imageDetails": [{"imageDigest": args[-1].split("=", 1)[1]}]}
        if args[:2] == ("eks", "describe-cluster"):
            return {
                "cluster": {
                    "arn": state["cluster_arn"],
                    "accessConfig": {"authenticationMode": state["auth_mode"]},
                }
            }
        if args[:2] == ("eks", "list-access-entries"):
            return {"accessEntries": state["access_entries"]}
        if args[:2] == ("lambda", "get-function-configuration"):
            flag = "true" if state["tick_enabled"] else "false"
            return {
                "Environment": {
                    "Variables": {
                        "AGENT_AUTHORITY_ENABLED": flag,
                        "ADP_WORK_CLAIMS_ENABLED": flag,
                    }
                }
            }
        pytest.fail("Unexpected AWS operation " + str(args[:2]))

    def command(*args):
        state["events"].append(("command", args[:2]))
        if args[0] == "git":
            return state["source"]
        if args[:2] == ("kubectl", "exec"):
            if state.get("runtime_failed"):
                raise subprocess.CalledProcessError(1, ["kubectl", "exec"])
            return "worker runtime and signing ready"
        pytest.fail("Unexpected command " + str(args[:2]))

    def kube(*args):
        state["events"].append(("kube", args[:3]))
        if args[:3] == ("get", "configmap", "aws-auth"):
            return {"data": state["aws_auth"]}
        if args[:2] == ("get", "serviceaccount"):
            return {
                "metadata": {
                    "annotations": {
                        "eks.amazonaws.com/role-arn": f"arn:aws:iam::{ACCOUNT}:role/adp-dev-agent-authority-worker-role"
                    }
                }
            }
        if args[:2] == ("get", "configmap"):
            return {
                "data": {
                    "AGENT_AUTHORITY_ENABLED": "true",
                    "ADP_RUN_TASKS_ENABLED": "true",
                    "ADP_WORK_CLAIMS_ENABLED": "true",
                    "AGENT_WORKER_IMAGE_DIGESTS": WORKER.split("@")[1],
                    "AGENT_TASK_SOURCE_ISOLATION_CONFIRMED": "false",
                }
            }
        if args[:2] == ("patch", "scaledjob"):
            patch = json.loads(args[-1])
            assert patch[0] == {
                "op": "test",
                "path": "/metadata/resourceVersion",
                "value": "123",
            }
            state["job"]["metadata"]["annotations"] = patch[1]["value"]
            return state["job"]
        pytest.fail("Unexpected Kubernetes operation " + str(args[:2]))

    def drain(directory, record):
        state["events"].append(("drain", record["scaledjob_uid"]))
        record["pause_started"] = True
        installation.save(directory, record)

    monkeypatch.setattr(installation, "aws", aws)
    monkeypatch.setattr(installation, "kube", kube)
    monkeypatch.setattr(installation.workers, "command", command)
    monkeypatch.setattr(
        installation.workers, "scaledjob", lambda: copy.deepcopy(state["job"])
    )
    monkeypatch.setattr(
        installation, "snapshot", lambda *args: copy.deepcopy(state["snapshot"])
    )
    monkeypatch.setattr(
        installation.workers,
        "check_drained",
        lambda: state["events"].append(("drained",)),
    )
    monkeypatch.setattr(
        installation.workers,
        "check_queue",
        lambda record: state["events"].append(("queue",)),
    )
    monkeypatch.setattr(
        installation,
        "sync_engine",
        lambda *args: state["events"].append(("engine", args[1:])),
    )
    monkeypatch.setattr(installation, "pause_and_drain", drain)
    monkeypatch.setattr(
        installation, "verify_iam", lambda *args: state["events"].append(("iam",))
    )
    marker = Mock()
    monkeypatch.setattr(installation.worker_marker, "initialize", marker)
    monkeypatch.setattr("boto3.client", lambda *args, **kwargs: object())
    (tmp_path / "webhook-ingress-preflight.tfstate").write_text(
        json.dumps(state["snapshot"])
    )
    return SimpleNamespace(directory=tmp_path, state=state, marker=marker, drain=drain)


def values(startup, module="webhook-ingress"):
    return json.loads(
        (startup.directory / f"worker-installation-{module}.tfvars.json").read_text()
    )


def configure(startup, *, fresh=False):
    installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev", fresh=fresh)
    installation.configure(startup.directory, WORKER, GATEWAY)
    fragment = json.loads(
        (
            installation.ROOT
            / "modules/agent-factory/webhook-ingress/infra/protected-worker-pod.json"
        ).read_text()
    )
    startup.state["job"]["spec"]["jobTargetRef"]["template"]["spec"] = {
        "serviceAccountName": fragment["serviceAccountName"],
        "volumes": fragment["volumes"],
        "containers": [
            {"name": "agent-worker", "image": WORKER, **fragment["container"]}
        ],
    }
    startup.state["snapshot"]["outputs"]["release_configuration"]["value"].update(
        values(startup)
    )


def test_fresh_start_requires_no_prior_snapshot_or_customer_qualification(startup):
    (startup.directory / "webhook-ingress-preflight.tfstate").unlink()
    record = installation.prepare(
        startup.directory, ACCOUNT, "us-east-1", "dev", fresh=True
    )
    assert record["initial_mode"] == "fresh" and record["phase"] == "prepared"
    assert not any(event[0] == "drain" for event in startup.state["events"])
    assert values(startup)["agent_worker_admission_paused"] is True
    assert values(startup)["agent_control_enabled"] is True
    assert not list(startup.directory.glob("*qualification*"))


@pytest.mark.parametrize("retained,explicit,maintenance,expected", [
    (None, None, False, True), (False, True, False, False),
    (True, False, False, False), (True, None, False, True),
    (None, None, True, False), (True, None, True, True),
])
def test_real_worker_preparation_retains_control_intent_and_pause(startup, retained, explicit, maintenance, expected):
    state = owned_state(active=True, paused=maintenance)
    if retained is not None:
        state["outputs"]["release_configuration"]["value"]["agent_control_enabled"] = retained
    startup.state.update(snapshot=state, job=live_job(active=True, paused=maintenance))
    (startup.directory / "webhook-ingress-preflight.tfstate").write_text(json.dumps(state))
    selection = startup.directory / "selected.tfvars.json"
    selection.write_text(json.dumps({} if explicit is None else {"agent_control_enabled": explicit}))
    record = installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev", task_selection_file=selection)
    assert values(startup)["agent_control_enabled"] is expected
    assert values(startup)["agent_worker_admission_paused"] is True
    assert record["initial_mode"] == ("maintenance" if maintenance else "serving")
    # A resume keeps the recorded intent instead of treating its temporary
    # installation pause or a changed source overlay as a new selection.
    selection.write_text(json.dumps({"agent_control_enabled": not expected}))
    installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev", task_selection_file=selection)
    assert values(startup)["agent_control_enabled"] is expected


def test_fresh_configure_sets_real_identity_before_readiness_and_keeps_customer_source_off(
    startup,
):
    configure(startup, fresh=True)
    overlay = values(startup)
    assert overlay["agent_authority_enabled"] is True
    assert overlay["agent_authority_runtime_ready"] is False
    assert overlay["agent_worker_admission_paused"] is True
    assert overlay["agent_task_source_isolation_confirmed"] is False
    assert overlay["agent_image"] == WORKER
    assert startup.marker.call_count == 1
    assert installation.read(startup.directory)["phase"] == "configured"


@pytest.mark.parametrize("changed", ["account", "source"])
def test_resume_refuses_changed_target_or_source_before_operations(startup, changed):
    installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev")
    before = list(startup.state["events"])
    if changed == "source":
        startup.state["source"] = "d" * 40
    with pytest.raises(ValueError, match="target or source changed"):
        installation.prepare(
            startup.directory,
            "999999999999" if changed == "account" else ACCOUNT,
            "us-east-1",
            "dev",
        )
    assert not any(
        event[0] in ("kube", "drain")
        for event in startup.state["events"][len(before) :]
    )


def test_interrupted_preparation_resumes_missing_drain_and_overlays(
    startup, monkeypatch
):
    monkeypatch.setattr(
        installation,
        "pause_and_drain",
        Mock(side_effect=ValueError("drain interrupted")),
    )
    with pytest.raises(ValueError, match="drain interrupted"):
        installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev")
    assert installation.read(startup.directory)["phase"] == "preparing"
    monkeypatch.setattr(installation, "pause_and_drain", startup.drain)
    record = installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev")
    assert record["phase"] == "prepared"
    assert values(startup)["agent_worker_admission_paused"] is True
    assert values(startup, "platform")["agent_authority_legacy_workers_drained"] is True


@pytest.mark.parametrize('resume', [False, True])
def test_task_intake_close_must_finish_before_any_worker_pause(startup, monkeypatch, resume):
    if resume:
        configure(startup)
        record = installation.read(startup.directory)
        record['human_tasks']['phase'] = 'ready'
        installation.save(startup.directory, record)
    events = []
    def close(owner, directory, record, webhook, gateway):
        events.append('close')
        record['human_tasks']['phase'] = 'selected'
        owner.save(directory, record)
    def drain(directory, record):
        events.append('drain')
        assert installation.read(directory)['human_tasks']['phase'] == 'draining'
        startup.drain(directory, record)
    monkeypatch.setattr(installation.internal_task_close, 'close', close)
    monkeypatch.setattr(installation.internal_tasks, 'drain', lambda *args: events.append('durable'))
    monkeypatch.setattr(installation, 'pause_and_drain', drain)
    installation.prepare(startup.directory, ACCOUNT, 'us-east-1', 'dev')
    assert events == (['close', 'durable', 'drain'] if resume else ['close', 'drain'])
    assert installation.read(startup.directory)['human_tasks']['phase'] == 'selected'


def test_unconfirmed_task_close_does_not_reach_worker_drain(startup, monkeypatch):
    close = Mock(side_effect=ValueError('admission close incomplete'))
    drain = Mock(side_effect=AssertionError('Must keep consumers available'))
    monkeypatch.setattr(installation.internal_task_close, 'close', close)
    monkeypatch.setattr(installation, 'pause_and_drain', drain)
    with pytest.raises(ValueError, match='admission close incomplete'):
        installation.prepare(startup.directory, ACCOUNT, 'us-east-1', 'dev')
    drain.assert_not_called()


def test_legacy_default_on_does_not_infer_no_accepted_tasks_from_disabled_flags(startup, monkeypatch):
    startup.state['snapshot']['resources'].append({
        'mode': 'managed', 'type': 'aws_dynamodb_table', 'name': 'webhook_events',
        'instances': [{'attributes': {'name': 'adp-dev-webhook-events'}}]})
    (startup.directory / 'webhook-ingress-preflight.tfstate').write_text(json.dumps(startup.state['snapshot']))
    events = []
    monkeypatch.setattr(installation.internal_tasks, 'drain', lambda *args: events.append('durable'))
    monkeypatch.setattr(installation, 'pause_and_drain', lambda *args: events.append('pause'))
    record = installation.prepare(startup.directory, ACCOUNT, 'us-east-1', 'dev')
    assert record['human_tasks']['selection_reason'] == 'legacy_unconfigured_default'
    assert record['human_tasks']['drain_required'] is True
    assert events == ['durable', 'pause']


def interrupted_gateway_configuration(initial_mode="prepared", source="d" * 40):
    state, job = owned_state(active=True), live_job(active=True)
    state["serial"] = 103
    state["outputs"]["release_configuration"]["value"].update(
        agent_authority_prepared=True, agent_authority_enabled=True,
        agent_authority_runtime_ready=False, agent_legacy_worker_admin_retired=True,
        agent_authority_legacy_workers_drained=True, agent_worker_admission_paused=True,
    )
    state["resources"].append({
        "mode": "managed", "type": "kubernetes_config_map", "name": "worker_gateway",
        "instances": [{"attributes": {
            "metadata": [{"name": "adp-worker-authority-config", "namespace": "adp-gateway",
                          "uid": "original-authority-config"}],
            "data": {"AGENT_AUTHORITY_ENABLED": "true", "ADP_WORK_CLAIMS_ENABLED": "true"},
        }}],
    })
    job["metadata"]["annotations"][installation.INSTALLATION] = json.dumps({
        "state_lineage": state["lineage"], "scaledjob_uid": job["metadata"]["uid"],
        "initial_mode": initial_mode, "source_sha": source,
    })
    return state, job


@pytest.mark.parametrize("mode", ["prepared", "fresh", "serving", "maintenance"])
def test_next_release_aligns_interrupted_engine_only_after_pause_and_drain(startup, monkeypatch, mode):
    state, job = interrupted_gateway_configuration(mode)
    state["outputs"]["release_configuration"]["value"]["agent_task_source_isolation_confirmed"] = True
    startup.state.update(snapshot=state, job=job)
    (startup.directory / "webhook-ingress-preflight.tfstate").write_text(json.dumps(state))
    original_overlay = installation.overlay

    def overlay(directory, module, values):
        startup.state["events"].append(("overlay", module))
        original_overlay(directory, module, values)

    monkeypatch.setattr(installation, "overlay", overlay)
    record = installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev")
    assert values(startup, "gateway") == {"orchestration_agent_authority_enabled": True}
    assert record["gateway_authority_recovery"] == {
        "state_lineage": state["lineage"], "state_serial": 103,
        "scaledjob_uid": job["metadata"]["uid"], "configmap_uid": "original-authority-config",
        "interrupted_source_sha": "d" * 40,
    }
    assert record["initial_mode"] == mode and record["phase"] == "prepared"
    assert record["customer_source_enabled"] is True
    assert values(startup) == {"agent_worker_admission_paused": True, "agent_legacy_upgrade_role_arn": "",
                               "agent_control_enabled": mode != "maintenance",
                               "internal_human_tasks_enabled": True,
                               "internal_human_tasks_admission_ready": False}
    assert values(startup, "platform") == {
        "agent_legacy_worker_admin_retired": True, "agent_authority_legacy_workers_drained": True,
    }
    assert startup.state["events"].index(("drain", job["metadata"]["uid"])) < startup.state["events"].index(("overlay", "gateway"))
    startup.marker.assert_not_called()


@pytest.mark.parametrize("fresh", [False, True])
def test_same_source_resume_recovers_current_configuration_not_old_preflight(startup, fresh):
    configure(startup, fresh=fresh)
    original = installation.read(startup.directory)
    state, job = interrupted_gateway_configuration(original["initial_mode"], SOURCE)
    startup.state.update(snapshot=state, job=job)
    # The preflight still describes the inactive worker before configuration.
    assert json.loads((startup.directory / "webhook-ingress-preflight.tfstate").read_text())["outputs"]["worker_security_rollout"]["value"]["active"] is False
    resumed = installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev", fresh=fresh)
    assert resumed["initial_mode"] == original["initial_mode"]
    assert resumed["gateway_authority_recovery"]["state_serial"] == 103
    assert values(startup, "gateway") == {"orchestration_agent_authority_enabled": True}


@pytest.mark.parametrize("kind", ["unannotated", "ready", "legacy", "fresh"])
def test_early_alignment_does_not_reinterpret_unrelated_or_unconfigured_drift(startup, kind):
    state, job = interrupted_gateway_configuration()
    if kind == "unannotated":
        job["metadata"]["annotations"].pop(installation.INSTALLATION)
    elif kind == "ready":
        state["outputs"]["release_configuration"]["value"]["agent_authority_runtime_ready"] = True
    elif kind == "legacy":
        state, job = owned_state(active=False, paused=False), live_job(active=False, paused=False)
    startup.state.update(snapshot=state, job=job)
    (startup.directory / "webhook-ingress-preflight.tfstate").write_text(json.dumps(state))
    record = installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev", fresh=kind == "fresh")
    assert "gateway_authority_recovery" not in record
    assert not (startup.directory / "worker-installation-gateway.tfvars.json").exists()


@pytest.mark.parametrize("invalid", [
    "enabled", "retired", "drained", "ready_type", "paused", "namespace", "name", "uid",
    "claims", "authority", "duplicate", "unowned", "deposed", "serial", "intent_uid", "intent_lineage",
])
def test_early_alignment_rejects_unproven_or_contradictory_canonical_configuration(startup, invalid):
    state, job = interrupted_gateway_configuration()
    saved = state["outputs"]["release_configuration"]["value"]
    resource = state["resources"][-1]
    attrs = resource["instances"][0]["attributes"]
    if invalid in ("enabled", "retired", "drained", "paused", "ready_type"):
        name = {"enabled": "agent_authority_enabled", "retired": "agent_legacy_worker_admin_retired",
                "drained": "agent_authority_legacy_workers_drained", "paused": "agent_worker_admission_paused",
                "ready_type": "agent_authority_runtime_ready"}[invalid]
        saved[name] = "false" if invalid == "ready_type" else False
    elif invalid in ("namespace", "name", "uid"):
        attrs["metadata"][0][invalid] = "" if invalid == "uid" else "foreign"
    elif invalid in ("claims", "authority"):
        attrs["data"]["ADP_WORK_CLAIMS_ENABLED" if invalid == "claims" else "AGENT_AUTHORITY_ENABLED"] = "false"
    elif invalid == "duplicate":
        state["resources"].append(copy.deepcopy(resource))
    elif invalid == "unowned":
        resource["module"] = "module.other"
    elif invalid == "deposed":
        resource["instances"][0]["deposed"] = "old"
    elif invalid == "serial":
        state["serial"] = True
    else:
        intent = json.loads(job["metadata"]["annotations"][installation.INSTALLATION])
        intent["scaledjob_uid" if invalid == "intent_uid" else "state_lineage"] = "foreign"
        job["metadata"]["annotations"][installation.INSTALLATION] = json.dumps(intent)
    startup.state.update(snapshot=state, job=job)
    (startup.directory / "webhook-ingress-preflight.tfstate").write_text(json.dumps(state))
    with pytest.raises(ValueError):
        installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev")
    assert not any(event[0] == "drain" for event in startup.state["events"])
    assert not (startup.directory / "worker-installation-gateway.tfvars.json").exists()


def test_interrupted_gateway_alignment_waits_for_successful_drain(startup, monkeypatch):
    state, job = interrupted_gateway_configuration()
    startup.state.update(snapshot=state, job=job)
    (startup.directory / "webhook-ingress-preflight.tfstate").write_text(json.dumps(state))
    monkeypatch.setattr(installation, "pause_and_drain", Mock(side_effect=ValueError("drain incomplete")))
    with pytest.raises(ValueError, match="drain incomplete"):
        installation.prepare(startup.directory, ACCOUNT, "us-east-1", "dev")
    assert not (startup.directory / "worker-installation-gateway.tfvars.json").exists()


@pytest.mark.parametrize("invalid", ["projection", "image", "runtime", "tick"])
def test_failed_readiness_never_marks_ready_or_opens_admission(startup, invalid):
    configure(startup)
    pod = startup.state["job"]["spec"]["jobTargetRef"]["template"]["spec"]
    if invalid == "projection":
        pod["volumes"] = []
    elif invalid == "image":
        pod["containers"][0]["image"] = WORKER.replace("b" * 64, "d" * 64)
    else:
        startup.state["runtime_failed" if invalid == "runtime" else "tick_enabled"] = (
            invalid == "runtime"
        )
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        installation.admit(startup.directory)
    assert installation.read(startup.directory)["phase"] == "configured"
    assert values(startup)["agent_authority_runtime_ready"] is False
    assert values(startup)["agent_worker_admission_paused"] is True


def test_admission_rechecks_live_readiness_and_completes_only_after_canonical_apply(
    startup,
):
    configure(startup)
    installation.verify(startup.directory)
    assert installation.read(startup.directory)["phase"] == "verified"
    before = startup.state["events"].count(("iam",))
    installation.admit(startup.directory)
    assert startup.state["events"].count(("iam",)) == before + 1
    assert values(startup)["agent_authority_runtime_ready"] is True
    assert values(startup)["agent_worker_admission_paused"] is False
    with pytest.raises(ValueError, match="Canonical state"):
        installation.complete(startup.directory)
    startup.state["snapshot"]["outputs"]["release_configuration"]["value"].update(
        values(startup)
    )
    startup.state["job"]["metadata"]["annotations"] = {}
    startup.state["job"]["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
    installation.complete(startup.directory)
    assert installation.read(startup.directory)["phase"] == "ready"


def test_failure_restores_pause_and_can_resume_verification(startup):
    configure(startup)
    installation.admit(startup.directory)
    startup.state["job"]["metadata"]["annotations"] = {}
    installation.fail_closed(startup.directory)
    assert values(startup)["agent_worker_admission_paused"] is True
    assert values(startup)["agent_authority_runtime_ready"] is False
    assert installation.read(startup.directory)["phase"] == "failed_paused"
    installation.verify(startup.directory)
    assert installation.read(startup.directory)["phase"] == "verified"


def test_failure_never_patches_a_replaced_workload(startup):
    configure(startup)
    startup.state["job"]["metadata"]["uid"] = "replacement"
    before = len(startup.state["events"])
    with pytest.raises(ValueError, match="replaced worker"):
        installation.fail_closed(startup.directory)
    assert not any(event[0] == "kube" for event in startup.state["events"][before:])


def test_operator_pause_remains_after_successful_readiness(startup):
    startup.state["snapshot"] = owned_state(active=True)
    startup.state["job"] = live_job(active=True)
    (startup.directory / "webhook-ingress-preflight.tfstate").write_text(
        json.dumps(startup.state["snapshot"])
    )
    configure(startup)
    installation.admit(startup.directory)
    assert values(startup)["agent_worker_admission_paused"] is True
    startup.state["snapshot"]["outputs"]["release_configuration"]["value"].update(
        values(startup)
    )
    installation.complete(startup.directory)
    assert installation.read(startup.directory)["phase"] == "maintenance"


def test_canonical_ready_flag_does_not_substitute_for_keda_readiness(
    startup, monkeypatch
):
    configure(startup)
    installation.admit(startup.directory)
    startup.state["snapshot"]["outputs"]["release_configuration"]["value"].update(
        values(startup)
    )
    startup.state["job"]["metadata"]["annotations"] = {}
    startup.state["job"]["status"]["conditions"] = []
    ticks = iter(range(0, 1000, 100))
    monkeypatch.setattr(installation.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(installation.time, "sleep", lambda seconds: None)
    with pytest.raises(ValueError, match="KEDA has not enabled"):
        installation.complete(startup.directory)
    assert installation.read(startup.directory)["phase"] == "admitting"


def test_failed_iam_readiness_cannot_be_replaced_by_a_saved_verified_phase(
    startup, monkeypatch
):
    configure(startup)
    installation.verify(startup.directory)
    monkeypatch.setattr(
        installation, "verify_iam", Mock(side_effect=ValueError("boundary changed"))
    )
    with pytest.raises(ValueError, match="boundary changed"):
        installation.admit(startup.directory)
    assert values(startup)["agent_authority_runtime_ready"] is False
    assert values(startup)["agent_worker_admission_paused"] is True


@pytest.mark.parametrize("mode", ["API", "API_AND_CONFIG_MAP"])
def test_basic_startup_accepts_owned_cluster_without_worker_grants(startup, mode):
    startup.state["auth_mode"] = mode
    installation.verify_cluster_access(
        {"account": ACCOUNT, "region": "us-east-1", "environment": "dev"}
    )
    if mode == "API":
        assert not any(event[0] == "kube" for event in startup.state["events"])


@pytest.mark.parametrize(
    "grant",
    [
        "legacy_entry",
        "protected_entry",
        "legacy_mapping",
        "protected_mapping",
        "account_mapping",
        "foreign_cluster",
        "legacy_auth_mode",
    ],
)
def test_retained_cluster_grant_or_foreign_identity_blocks_automatic_readiness(
    startup, grant
):
    legacy = f"arn:aws:iam::{ACCOUNT}:role/adp-dev-agent-scaledjob-role"
    protected = f"arn:aws:iam::{ACCOUNT}:role/adp-dev-agent-authority-worker-role"
    if grant.endswith("_entry"):
        startup.state["access_entries"] = [
            legacy if grant.startswith("legacy") else protected
        ]
    elif grant in ("legacy_mapping", "protected_mapping"):
        startup.state["aws_auth"]["mapRoles"] = json.dumps(
            [
                {
                    "rolearn": legacy if grant.startswith("legacy") else protected,
                    "groups": ["system:masters"],
                }
            ]
        )
    elif grant == "account_mapping":
        startup.state["aws_auth"]["mapAccounts"] = json.dumps([ACCOUNT])
    elif grant == "foreign_cluster":
        startup.state["cluster_arn"] = startup.state["cluster_arn"].replace(
            ACCOUNT, "999999999999"
        )
    else:
        startup.state["auth_mode"] = "CONFIG_MAP"
    configure(startup)
    with pytest.raises(ValueError):
        installation.admit(startup.directory)
    assert values(startup)["agent_authority_runtime_ready"] is False
    assert values(startup)["agent_worker_admission_paused"] is True
