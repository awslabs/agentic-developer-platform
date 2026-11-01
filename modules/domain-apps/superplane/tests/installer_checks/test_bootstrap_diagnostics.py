"""The original diagnostic provenance is finite and cannot excuse arbitrary exec."""

import copy
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from installation import bootstrap_diagnostics as diagnostics
from installation.planning_recovery import source_pod


@pytest.fixture
def history(monkeypatch):
    from installation import planning_recovery

    known = json.loads((diagnostics.ROOT / "qualification.json").read_text())
    events = json.loads(
        (
            Path(__file__).with_name("fixtures") / "bootstrap-diagnostic-source.json"
        ).read_text()
    )
    for execution in known["execs"]:
        code = (
            diagnostics.ROOT / known["sources"][execution["query_hash"]]
        ).read_text()
        query = [
            ("command", value)
            for value in ("/opt/executor/bin/python", "-S", "-c", code)
        ]
        query += [
            ("container", "paid-worker"),
            ("stderr", "true"),
            ("stdin", "true"),
            ("stdout", "true"),
        ]
        uri = (
            f"/api/v1/namespaces/{known['namespace']}/pods/{known['pod_name']}/exec?"
            + urlencode(query)
        )
        for stage in execution["stages"]:
            value = {
                "auditID": execution["audit_id"],
                "stage": stage["stage"],
                "verb": "get",
                "responseStatus": {"code": 101},
                "requestReceivedTimestamp": execution["time"],
                "stageTimestamp": stage["stage_timestamp"],
                "requestURI": uri,
                "objectRef": {
                    "resource": "pods",
                    "namespace": known["namespace"],
                    "name": known["pod_name"],
                    "apiVersion": "v1",
                    "subresource": "exec",
                },
                "user": {
                    "username": execution["user_arn"],
                    "extra": {
                        "arn": [execution["user_arn"]],
                        "principalId": execution["principal_id"],
                        "canonicalArn": execution["canonical_arn"],
                        "sessionName": [execution["user_arn"].rsplit("/", 1)[1]],
                    },
                },
                "sourceIPs": execution["source_ips"],
                "userAgent": execution["user_agent"],
            }
            events.append(
                {
                    "eventId": stage["event_id"],
                    "logStreamName": "kube-apiserver-audit-original",
                    "message": json.dumps(value),
                }
            )
    environment = json.loads(
        (
            Path(__file__).with_name("fixtures") / "bootstrap-diagnostic-configmap.json"
        ).read_text()
    )
    monkeypatch.setattr(
        planning_recovery, "kubectl", lambda *args: json.dumps(environment)
    )
    config_events = [
        {
            "logStreamName": "kube-apiserver-audit-original",
            "message": json.dumps(
                {
                    "verb": "get",
                    "objectRef": {
                        "resource": "configmaps",
                        "namespace": "superplane",
                        "name": "superplane-paid-worker-config",
                    },
                }
            ),
        }
    ]
    client = SimpleNamespace(
        get_paginator=lambda name: SimpleNamespace(
            paginate=lambda **kwargs: [
                {
                    "events": config_events
                    if "superplane-paid-worker-config" in kwargs["filterPattern"]
                    else events
                }
            ]
        )
    )
    session = SimpleNamespace(
        client=lambda *args, **kwargs: client,
        fixture_environment=environment,
        fixture_config_events=config_events,
    )
    args = dict(
        cluster=known["cluster"],
        namespace=known["namespace"],
        name=known["pod_name"],
        uid=known["pod_uid"],
        acquired_at=datetime(2026, 10, 28, 21, 24, tzinfo=timezone.utc),
        now=datetime(2026, 10, 28, 23, 20, tzinfo=timezone.utc),
    )
    return session, events, args


def test_exact_original_diagnostics_are_bootstrap_only(history):
    session, _, args = history
    with pytest.raises(ValueError):
        source_pod(session, **args)
    pod, evidence = source_pod(session, **args, bootstrap_diagnostics=True)
    assert pod["metadata"]["uid"] == args["uid"]
    assert set(evidence) == {"log_group", "creation_event_id", "terminal_event_ids"}


@pytest.mark.parametrize(
    "change",
    [
        "missing-stage",
        "all-missing",
        "extra-stage",
        "replayed-stage",
        "event-id",
        "audit-id",
        "command",
        "operator",
        "principal",
        "time",
        "status",
        "attach",
        "ephemeral",
        "source-image",
        "source-environment",
        "source-mount",
        "source-workdir",
        "source-readonly",
    ],
)
@pytest.mark.parametrize("historical", [False, True])
def test_changed_diagnostic_provenance_refused(history, change, historical):
    session, events, args = history
    if change == "missing-stage":
        events.pop()
    elif change == "all-missing":
        del events[2:]
    elif change in {"extra-stage", "replayed-stage"}:
        events.append(copy.deepcopy(events[-1]))
        if change == "extra-stage":
            events[-1]["eventId"] = "new-event"
    elif change == "event-id":
        events[-1]["eventId"] = "new-event"
    elif change.startswith("source-"):
        for event in events[:2]:
            value = json.loads(event["message"])
            container = value["responseObject"]["spec"]["containers"][0]
            if change == "source-image":
                container["image"] += "different"
            elif change == "source-environment":
                container["env"].append({"name": "PYTHONPATH", "value": "/tmp"})
            elif change == "source-workdir":
                container["workingDir"] = "/tmp"
            elif change == "source-readonly":
                container["securityContext"]["readOnlyRootFilesystem"] = False
            else:
                container["volumeMounts"].append(
                    {"name": "temporary", "mountPath": "/opt/executor"}
                )
            event["message"] = json.dumps(value)
    else:
        value = json.loads(events[-1]["message"])
        if change == "audit-id":
            value["auditID"] = "new-audit"
        elif change == "command":
            value["requestURI"] += "&command=unexpected"
        elif change == "operator":
            value["user"]["username"] += "-other"
        elif change == "principal":
            value["user"]["extra"]["principalId"] = ["different-role"]
        elif change == "time":
            value["stageTimestamp"] = "2026-10-28T23:00:00Z"
        elif change == "status":
            value["responseStatus"]["code"] = 200
        else:
            value["objectRef"]["subresource"] = (
                "attach" if change == "attach" else "ephemeralcontainers"
            )
        events[-1]["message"] = json.dumps(value)

    def never_qualify(*args):
        raise AssertionError("Invalid source audit reached environment qualification")

    with pytest.raises(ValueError):
        source_pod(
            session,
            **args,
            bootstrap_diagnostics=True,
            environment_history=SimpleNamespace(qualify=never_qualify)
            if historical
            else None,
        )


@pytest.mark.parametrize("change", ["data", "uid", "version", "mutation", "no-history"])
def test_original_envfrom_requires_current_data_and_complete_mutation_history(
    history, change
):
    session, _, args = history
    if change == "data":
        session.fixture_environment["data"]["PYTHONPATH"] = "/tmp"
    elif change == "uid":
        session.fixture_environment["metadata"]["uid"] = "replacement"
    elif change == "version":
        session.fixture_environment["metadata"]["resourceVersion"] = "replacement"
    elif change == "no-history":
        session.fixture_config_events.clear()
    else:
        value = json.loads(session.fixture_config_events[0]["message"])
        value["verb"] = "patch"
        session.fixture_config_events[0]["message"] = json.dumps(value)
    with pytest.raises(ValueError):
        source_pod(session, **args, bootstrap_diagnostics=True)
