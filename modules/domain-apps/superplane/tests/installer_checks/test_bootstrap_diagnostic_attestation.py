"""An owner manifest never becomes proof of stdin or bypasses native review."""

import copy
import hashlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from harness_jobs import bootstrap_diagnostic_attestation as contract
from harness_jobs.bootstrap_provenance_assumption import (
    JOURNAL_FIELDS,
    SOURCE_FIELDS,
    digest,
)

from installation import bootstrap_diagnostic_attestation as collector
from installation.bootstrap_diagnostics import mutation_identity
from installation.planning_recovery import source_pod


@pytest.fixture
def attested(tmp_path, monkeypatch):
    uid = "11111111-1111-4111-8111-111111111111"
    pod = {
        "kind": "Pod",
        "metadata": {
            "name": "source",
            "namespace": "superplane",
            "uid": uid,
            "creationTimestamp": "2026-11-13T01:00:00Z",
        },
        "spec": {
            "containers": [
                {
                    "name": "paid-worker",
                    "image": "example@sha256:" + "a" * 64,
                    "securityContext": {"readOnlyRootFilesystem": True},
                }
            ],
            "volumes": [],
        },
        "status": {"phase": "Pending"},
    }
    events, execs, programs = [], [], {}

    def event(key, value):
        item = {
            "eventId": key,
            "message": json.dumps(value),
            "logStreamName": "kube-apiserver-audit-fixture",
            "timestamp": int(
                datetime.fromisoformat(value["stageTimestamp"]).timestamp() * 1000
            ),
        }
        events.append(item)

    for i, phase in enumerate(("Pending", "Failed")):
        observed = copy.deepcopy(pod)
        observed["status"]["phase"] = phase
        event(
            "mutation-" + str(i),
            {
                "verb": "create" if i == 0 else "delete",
                "stage": "ResponseComplete",
                "stageTimestamp": f"2026-11-13T0{1 + i}:00:00Z",
                "responseStatus": {"code": 201 if i == 0 else 200},
                "objectRef": {
                    "resource": "pods",
                    "namespace": "superplane",
                    "name": "source",
                },
                "responseObject": observed,
            },
        )
    for i in range(8):
        stdin = i < 7
        audit_id = f"00000000-0000-4000-8000-{i:012d}"
        query = {
            "command": ["python", "-"] if stdin else ["ps", "-eo", "pid,comm"],
            "container": ["paid-worker"],
            "stdout": ["true"],
            "stderr": ["true"],
            **({"stdin": ["true"]} if stdin else {}),
        }
        uri = "/api/v1/namespaces/superplane/pods/source/exec?" + urlencode(
            query, doseq=True
        )
        run = {
            "audit_id": audit_id,
            "query": query,
            "request_uri_sha256": hashlib.sha256(uri.encode()).hexdigest(),
            "actor_sha256": digest({"username": "owner"}),
            "source_origin": "operator-attested-stdin"
            if stdin
            else "protected-request-uri",
            "stages": [],
        }
        if stdin:
            program = f"print({i})\n".encode()
            sha = hashlib.sha256(program).hexdigest()
            path = tmp_path / (sha + ".py")
            path.write_bytes(program)
            programs[sha] = path
            run["program_sha256"] = sha
        else:
            run["command_sha256"] = digest(query["command"])
        for j, stage in enumerate(("ResponseStarted", "ResponseComplete")):
            key, at = f"exec-{i}-{j}", f"2026-11-13T01:{i + 1:02d}:0{j}Z"
            event(
                key,
                {
                    "auditID": audit_id,
                    "verb": "get",
                    "stage": stage,
                    "stageTimestamp": at,
                    "responseStatus": {"code": 101},
                    "user": {"username": "owner"},
                    "requestURI": uri,
                    "objectRef": {
                        "resource": "pods",
                        "namespace": "superplane",
                        "name": "source",
                        "subresource": "exec",
                    },
                },
            )
            run["stages"].append(
                {"event_id": key, "stage": stage, "time": at, "response_code": 101}
            )
        execs.append(run)
    journal = {k: k for k in JOURNAL_FIELDS if k != "plan_sha256"}
    journal.update(
        plan_json=json.dumps({"grants": []}),
        progress_json=json.dumps({"phase": "revoked", "complete": True}),
        revoked=True,
    )
    source = {
        "operation_id": "operation",
        "workspace_id": "workspace",
        "source_pod_name": "source",
        "source_pod_uid": uid,
        "source_image": pod["spec"]["containers"][0]["image"],
    }
    manifest = {
        "version": 1,
        "kind": contract.KIND,
        "local_programs_reviewed_as_read_only": True,
        "cluster": "management",
        "namespace": "superplane",
        "pod_name": "source",
        "pod_uid": uid,
        "image": source["source_image"],
        "source_binding": source,
        "journal_binding": {
            **{k: journal[k] for k in JOURNAL_FIELDS if k != "plan_sha256"},
            "plan_sha256": digest({"grants": []}),
        },
        "closed_progress": json.loads(journal["progress_json"]),
        "closed_progress_sha256": digest(json.loads(journal["progress_json"])),
        "container_sha256": digest(pod["spec"]["containers"][0]),
        "pod_volumes_sha256": digest([]),
        "creation_event_id": "mutation-0",
        "terminal_event_ids": ["mutation-1"],
        "protected_event_hashes": {
            e["eventId"]: hashlib.sha256(e["message"].encode()).hexdigest()
            for e in events
        },
        "execs": execs,
        "mutations": {
            e["eventId"]: mutation_identity(json.loads(e["message"]))
            for e in events[:2]
        },
    }
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    context = collector.OwnerAttestedDiagnosticHistory(
        manifest_path=path,
        manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        program_paths=programs,
    )
    # Native closure validation has its own PostgreSQL tests. This source test
    # exercises the real archive reader and every manifest/provenance check.
    closure = {
        "operation": {
            "operation_id": "operation",
            "workspace_id": "workspace",
            "org_id": "org",
            "plan_digest": "plan",
        },
        "call": {"attempt_id": "source#1", "fence_token": 8},
    }
    monkeypatch.setattr(collector, "validate_closure", lambda value: value)
    context.bind_descriptor(
        {
            **source,
            "org_id": "org",
            "plan_digest": "plan",
            "source_principal": "source#1",
            "source_fence": 8,
            "settled_bootstrap": closure,
        }
    )
    environment_calls = []
    monkeypatch.setattr(
        collector, "environment", lambda *a, **kw: environment_calls.append(kw)
    )
    session = SimpleNamespace(
        client=lambda *a, **kw: SimpleNamespace(
            get_paginator=lambda _: SimpleNamespace(
                paginate=lambda **kw: iter([{"events": events}])
            )
        )
    )
    kwargs = dict(
        cluster="management",
        namespace="superplane",
        name="source",
        uid=uid,
        acquired_at=datetime(2026, 11, 13, 1, 0, 1, tzinfo=UTC),
        now=datetime(2026, 11, 13, 3, tzinfo=UTC),
        bootstrap_diagnostics=True,
        provenance_assumption=context,
    )
    return SimpleNamespace(**locals())


def test_seven_records_are_carried_as_uncertainty_not_execution_proof(attested):
    c = attested
    c.context.bind_journal(c.journal)
    _, audit = source_pod(c.session, **c.kwargs)
    value = audit["provenance_assumption"]
    assert len(value["stdin_records"]) == 7
    assert value["executed_stdin_verified"] is False
    assert value["classification"] == contract.CLASSIFICATION
    assert value["source_binding_sha256"] == digest(
        {k: c.source[k] for k in SOURCE_FIELDS}
    )
    assert len(c.environment_calls) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "missing-event",
        "extra-stream",
        "changed-program",
        "changed-manifest",
        "changed-journal",
        "claimed-stdin-proof",
    ],
)
def test_unreviewed_change_refuses_before_owner_publication(attested, fault):
    c = attested
    if fault == "missing-event":
        c.events.pop()
    elif fault == "extra-stream":
        c.events.append({**c.events[-1], "eventId": "unreviewed"})
    elif fault == "changed-program":
        next(iter(c.programs.values())).write_text("raise RuntimeError('changed')")
    elif fault == "changed-manifest":
        c.path.write_text(c.path.read_text() + "\n")
    elif fault == "changed-journal":
        c.journal["progress_json"] = json.dumps({"phase": "revoking"})
    with pytest.raises(ValueError):
        if fault == "claimed-stdin-proof":
            value = {**c.context.metadata(), "executed_stdin_verified": True}
            contract.validate(value, closure_sha256=value["closure_sha256"])
        else:
            c.context.bind_journal(c.journal)
            source_pod(c.session, **c.kwargs)
