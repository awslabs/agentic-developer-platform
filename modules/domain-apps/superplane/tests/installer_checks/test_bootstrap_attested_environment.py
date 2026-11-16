"""Post-terminal metadata audit never becomes proof of omitted request bytes."""

import copy
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from harness_jobs.bootstrap_diagnostic_attestation import (
    ENVIRONMENT_KIND,
    validate_environment,
)

from installation import planning_recovery
from installation.bootstrap_attested_environment import AttestedEnvironment
from installation.bootstrap_diagnostics import digest
from installation.config import LABEL
from installation.runtime_maintenance import payload


@pytest.fixture
def maintenance(tmp_path, monkeypatch):
    owner = "a" * 24
    config = {
        "kind": "ConfigMap",
        "apiVersion": "v1",
        "data": {"AWS_REGION": "us-east-1"},
        "metadata": {
            "name": "runtime",
            "namespace": "superplane",
            "uid": "original",
            "resourceVersion": "7",
            "creationTimestamp": "2026-11-13T00:00:00Z",
            "labels": {LABEL: owner},
        },
    }
    plan = {
        "installation_id": owner,
        "run_id": "native-pause",
        "objects": [
            {
                "kind": "ConfigMap",
                "name": "runtime",
                "namespace": "superplane",
                "before": payload(config),
                "after": payload(config),
            }
        ],
    }
    receipt = {
        "installation_id": owner,
        "run_id": "native-pause",
        "started_at": "2026-11-13T02:00:01Z",
        "status": "verified-paused-for-image-maintenance",
        "approved_pause_plan_sha256": digest(plan),
        "objects": [
            {
                "kind": "ConfigMap",
                "name": "runtime",
                "namespace": "superplane",
                "uid": "original",
            }
        ],
        "deployment_identity_verification": {
            "expected_role_arn": "arn:aws:iam::123456789012:role/original-installer",
            "expected_role_id": "original-role-id",
            "verified_at": "2026-11-13T02:10:00Z",
        },
    }
    review = {
        "plan_sha256": digest(plan),
        "deltas": [{"kind": "ConfigMap", "name": "runtime", "changes": []}],
    }
    archive = {
        "installation_id": owner,
        "references": [{"plan": plan, "review": review, "receipt": receipt}],
    }
    path = tmp_path / "native-archive.json"
    records, events = [], []
    for i, dry in enumerate((True, False)):
        uri = (
            "/api/v1/namespaces/superplane/configmaps/runtime?fieldManager=superplane-installer&fieldValidation=Strict&force=false&timeout=30s"
            + ("&dryRun=All" if dry else "")
        )
        at = f"2026-11-13T02:0{i + 1}:00Z"
        value = {
            "verb": "patch",
            "stage": "ResponseComplete",
            "auditID": f"audit-{i}",
            "responseStatus": {"code": 200},
            "requestReceivedTimestamp": at,
            "stageTimestamp": at,
            "objectRef": {
                "resource": "configmaps",
                "name": "runtime",
                "namespace": "superplane",
            },
            "requestURI": uri,
            "user": {
                "extra": {
                    "canonicalArn": [
                        receipt["deployment_identity_verification"]["expected_role_arn"]
                    ],
                    "principalId": ["original-role-id"],
                }
            },
        }
        event = {
            "eventId": f"patch-{i}",
            "message": json.dumps(value),
            "logStreamName": "kube-apiserver-audit-test",
        }
        records.append(
            {
                "event_id": event["eventId"],
                "message_sha256": hashlib.sha256(event["message"].encode()).hexdigest(),
                "audit_id": value["auditID"],
                "actor_sha256": digest(value["user"]),
                "request_uri_sha256": hashlib.sha256(uri.encode()).hexdigest(),
                "time": at,
                "dry_run": dry,
                "plan_sha256": digest(plan),
                "receipt_sha256": digest(receipt),
            }
        )
        events.append(event)
    events.append(
        {
            "eventId": "read",
            "message": json.dumps({"verb": "get"}),
            "logStreamName": "kube-apiserver-audit-test",
        }
    )
    known = {
        "cluster": "management",
        "environment_configmap": {
            "name": "runtime",
            "namespace": "superplane",
            "uid": "original",
            "resource_version": "7",
            "data_sha256": digest(config["data"]),
        },
        "environment_maintenance": records,
    }

    def seal():
        path.write_text(json.dumps(archive))
        for record in records:
            record["plan_sha256"] = digest(plan)
            record["receipt_sha256"] = digest(receipt)
        known["environment_assumption"] = {
            "kind": ENVIRONMENT_KIND,
            "executed_payload_verified": False,
            "installation_id": owner,
            "archive_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "configmap_sha256": digest(payload(config)),
            "maintenance_sha256": digest(records),
        }

    def change_event(index, change):
        value = json.loads(events[index]["message"])
        change(value)
        events[index]["message"] = json.dumps(value)
        records[index].update(
            message_sha256=hashlib.sha256(
                events[index]["message"].encode()
            ).hexdigest(),
            actor_sha256=digest(value["user"]),
            time=value["stageTimestamp"],
            request_uri_sha256=hashlib.sha256(value["requestURI"].encode()).hexdigest(),
        )

    seal()
    monkeypatch.setattr(planning_recovery, "kubectl", lambda *args: json.dumps(config))
    session = SimpleNamespace(
        client=lambda *args, **kwargs: SimpleNamespace(
            get_paginator=lambda _: SimpleNamespace(
                paginate=lambda **kwargs: iter([{"events": events}])
            )
        )
    )
    pod = {
        "spec": {
            "containers": [{"envFrom": [{"configMapRef": {"name": "runtime"}}]}],
            "volumes": [],
        }
    }

    def qualify():
        context = AttestedEnvironment(known, path)
        return context.qualify(
            session,
            pod,
            datetime(2026, 11, 13, 1, tzinfo=UTC),
            datetime(2026, 11, 13, 2, tzinfo=UTC),
            "us-east-1",
        )

    return SimpleNamespace(**locals())


def test_exact_post_terminal_dry_run_and_apply_keep_payload_uncertainty(maintenance):
    result = maintenance.qualify()
    assert result == maintenance.known["environment_assumption"]
    assert validate_environment(result)["executed_payload_verified"] is False


def add_later_dry_run(maintenance):
    value = json.loads(maintenance.events[0]["message"])
    value.update(
        auditID="later-dry-run",
        requestReceivedTimestamp="2026-11-13T03:00:00Z",
        stageTimestamp="2026-11-13T03:00:00Z",
    )
    event = {
        **maintenance.events[0],
        "eventId": "later-dry-run",
        "message": json.dumps(value),
    }
    maintenance.events.append(event)
    return value, event


def test_later_owner_server_dry_run_does_not_change_environment_assumption(maintenance):
    add_later_dry_run(maintenance)
    assert maintenance.qualify() == maintenance.known["environment_assumption"]


@pytest.mark.parametrize("manager", ["adp-superplane-install", "another-installer"])
def test_later_owner_dry_run_field_manager_is_not_authority(maintenance, manager):
    value, event = add_later_dry_run(maintenance)
    value["requestURI"] = value["requestURI"].replace(
        "fieldManager=superplane-installer", "fieldManager=" + manager
    )
    event["message"] = json.dumps(value)
    assert maintenance.qualify() == maintenance.known["environment_assumption"]


@pytest.mark.parametrize(
    "fault",
    [
        "real-write",
        "duplicate-dry-run",
        "empty-dry-run",
        "foreign-owner",
        "foreign-object",
        "subresource",
        "before-terminal",
        "uncompleted",
        "unsuccessful",
        "reused-audit",
        "extra-query",
        "empty-manager",
        "duplicate-manager",
    ],
)
def test_later_dry_run_requires_exact_protected_owner_request(maintenance, fault):
    value, event = add_later_dry_run(maintenance)
    if fault == "real-write":
        value["requestURI"] = value["requestURI"].replace("&dryRun=All", "")
    elif fault == "duplicate-dry-run":
        value["requestURI"] += "&dryRun=All"
    elif fault == "empty-dry-run":
        value["requestURI"] = value["requestURI"].replace("dryRun=All", "dryRun=")
    elif fault == "foreign-owner":
        value["user"]["extra"]["principalId"] = ["foreign"]
    elif fault == "foreign-object":
        value["objectRef"]["name"] = "foreign"
    elif fault == "subresource":
        value["objectRef"]["subresource"] = "status"
    elif fault == "before-terminal":
        value["requestReceivedTimestamp"] = "2026-11-13T01:59:59Z"
    elif fault == "uncompleted":
        value["stage"] = "RequestReceived"
    elif fault == "unsuccessful":
        value["responseStatus"]["code"] = 500
    elif fault == "reused-audit":
        value["auditID"] = "audit-0"
    elif fault == "empty-manager":
        value["requestURI"] = value["requestURI"].replace(
            "fieldManager=superplane-installer", "fieldManager="
        )
    elif fault == "duplicate-manager":
        value["requestURI"] += "&fieldManager=another-installer"
    else:
        value["requestURI"] += "&unreviewed=true"
    event["message"] = json.dumps(value)
    with pytest.raises(ValueError):
        maintenance.qualify()


@pytest.mark.parametrize(
    "fault",
    [
        "missing-event",
        "extra-event",
        "during-source",
        "other-owner",
        "changed-payload",
        "unmatched-patch",
        "changed-archive",
        "claimed-proof",
    ],
)
def test_environment_assumption_cannot_hide_other_mutations(maintenance, fault):
    c = maintenance
    if fault == "missing-event":
        c.events.pop(0)
    elif fault == "extra-event":
        c.events.append({**c.events[0], "eventId": "unreviewed"})
    elif fault == "during-source":
        c.change_event(
            1,
            lambda v: v.update(
                requestReceivedTimestamp="2026-11-13T01:59:59Z",
                stageTimestamp="2026-11-13T01:59:59Z",
            ),
        )
        c.seal()
    elif fault == "other-owner":
        c.change_event(1, lambda v: v["user"]["extra"].update(principalId=["foreign"]))
        c.seal()
    elif fault == "changed-payload":
        c.plan["objects"][0]["after"] = copy.deepcopy(c.plan["objects"][0]["after"])
        c.plan["objects"][0]["after"]["data"]["AWS_REGION"] = "us-west-2"
        c.review["plan_sha256"] = c.receipt["approved_pause_plan_sha256"] = digest(
            c.plan
        )
        c.seal()
    elif fault == "unmatched-patch":
        c.change_event(
            1, lambda v: v.update(requestURI=v["requestURI"] + "&dryRun=All")
        )
        c.seal()
    elif fault == "changed-archive":
        c.path.write_text(c.path.read_text() + " ")
    else:
        c.known["environment_assumption"]["executed_payload_verified"] = True
    with pytest.raises(ValueError):
        c.qualify()
