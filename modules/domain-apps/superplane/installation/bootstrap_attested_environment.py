"""Exact post-terminal no-change maintenance, with missing payload bytes explicit.

The protected archive proves actor, timing and the complete request history.
Private native plans/receipts attest the old payload; they do not turn omitted
Kubernetes request bodies into protected evidence. Native review carries that
distinction in the same immutable diagnostic attestation.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from harness_jobs.bootstrap_diagnostic_attestation import validate_environment

from .bootstrap_diagnostics import digest, instant
from .config import LABEL
from .provider_authority import require
from .runtime_maintenance import payload


def owner_dry_run(value, expected, owners, ended, now):
    """A protected server dryRun=All request cannot persist a ConfigMap patch."""
    try:
        ref, extra = value["objectRef"], value["user"]["extra"]
        parsed = urlsplit(value["requestURI"])
        query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True)
        manager = query.get("fieldManager", [])
        return (
            value["verb"] == "patch"
            and value["stage"] == "ResponseComplete"
            and value["responseStatus"]["code"] == 200
            and isinstance(value["auditID"], str)
            and bool(value["auditID"])
            and ref.get("resource") == "configmaps"
            and all(ref.get(k) == expected[k] for k in ("namespace", "name"))
            and not ref.get("subresource")
            and any(
                extra.get("canonicalArn") == [arn]
                and extra.get("principalId") == [role_id]
                for arn, role_id in owners
            )
            and ended
            < instant(value["requestReceivedTimestamp"])
            <= instant(value["stageTimestamp"])
            <= now
            and not parsed.scheme
            and not parsed.netloc
            and not parsed.fragment
            and parsed.path
            == f"/api/v1/namespaces/{expected['namespace']}/configmaps/{expected['name']}"
            # Field ownership metadata is not the caller's identity. The exact
            # owner above and server dryRun=All establish this nonpersistent request.
            and len(manager) == 1
            and bool(manager[0])
            and query
            == {
                "dryRun": ["All"],
                "fieldManager": manager,
                "fieldValidation": ["Strict"],
                "force": ["false"],
                "timeout": ["30s"],
            }
        )
    except (KeyError, TypeError, ValueError):
        return False


class AttestedEnvironment:
    def __init__(self, known, archive_path):
        self.known = known
        self.assumption = validate_environment(known["environment_assumption"])
        require(archive_path is not None)
        self.path = Path(archive_path)
        self.archive = self.read_archive()
        require(set(self.archive) == {"installation_id", "references"})
        require(self.archive["installation_id"] == self.assumption["installation_id"])
        self.records = known["environment_maintenance"]
        require(1 <= len(self.records) <= 32)
        require(len({r["event_id"] for r in self.records}) == len(self.records))
        require(digest(self.records) == self.assumption["maintenance_sha256"])

    def read_archive(self):
        raw = self.path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == self.assumption["archive_sha256"])
        return json.loads(raw)

    def qualify(self, session, pod, created, ended, management_region):
        from .planning_recovery import kubectl

        known, expected = self.known, self.known["environment_configmap"]

        def read():
            return json.loads(
                kubectl(
                    "-n",
                    expected["namespace"],
                    "get",
                    "configmap",
                    expected["name"],
                    "-o",
                    "json",
                )
            )

        before = read()
        meta = before["metadata"]
        owner = self.assumption["installation_id"]
        require(
            before["kind"] == "ConfigMap"
            and before["apiVersion"] == "v1"
            and not before.get("binaryData")
            and all(meta[k] == expected[k] for k in ("name", "namespace", "uid"))
            and meta["resourceVersion"] == expected["resource_version"]
            and meta.get("labels", {}).get(LABEL) == owner
            and instant(meta["creationTimestamp"]) < created < ended
            and digest(before["data"]) == expected["data_sha256"]
            and digest(payload(before)) == self.assumption["configmap_sha256"]
            and not any(k.startswith("PYTHON") for k in before["data"])
        )
        worker = pod["spec"]["containers"][0]
        require(worker.get("envFrom") == [{"configMapRef": {"name": expected["name"]}}])
        require(
            all(
                not e.get("valueFrom", {}).get("configMapKeyRef")
                for e in worker.get("env", [])
            )
        )
        for volume in pod["spec"]["volumes"]:
            require(volume.get("configMap", {}).get("name") != expected["name"])
            require(
                all(
                    v.get("configMap", {}).get("name") != expected["name"]
                    for v in volume.get("projected", {}).get("sources", [])
                )
            )
        references = {}
        for ref in self.archive["references"]:
            require(set(ref) == {"plan", "review", "receipt"})
            plan, review, receipt = (ref[k] for k in ("plan", "review", "receipt"))
            require(plan["installation_id"] == receipt["installation_id"] == owner)
            require(plan["run_id"] == receipt["run_id"])
            require(review["plan_sha256"] == digest(plan))
            selected = [
                r
                for r in plan["objects"]
                if (r["kind"], r["name"], r["namespace"])
                == ("ConfigMap", expected["name"], expected["namespace"])
            ]
            require(
                len(selected) == 1
                and selected[0]["before"] == selected[0]["after"] == payload(before)
            )
            changes = [
                r
                for r in review["deltas"]
                if (r["kind"], r["name"]) == ("ConfigMap", expected["name"])
            ]
            require(len(changes) == 1 and changes[0]["changes"] == [])
            key = (digest(plan), digest(receipt))
            require(key not in references)
            references[key] = receipt
        require(
            set(references)
            == {(r["plan_sha256"], r["receipt_sha256"]) for r in self.records}
        )
        expected_events = {r["event_id"]: r for r in self.records}
        owners = {
            (
                receipt["deployment_identity_verification"]["expected_role_arn"],
                receipt["deployment_identity_verification"]["expected_role_id"],
            )
            for receipt in references.values()
        }
        audit_ids = {r["audit_id"] for r in self.records}
        dry_run_events = set()
        client = session.client(
            "logs", **({"region_name": management_region} if management_region else {})
        )
        now, seen, count, reads = datetime.now(timezone.utc), set(), 0, 0
        pattern = (
            '{ $.objectRef.resource = "configmaps" && $.objectRef.namespace = '
            + json.dumps(expected["namespace"])
            + " && ($.objectRef.name = "
            + json.dumps(expected["name"])
            + " || $.responseObject.metadata.name = "
            + json.dumps(expected["name"])
            + ") }"
        )
        for page in client.get_paginator("filter_log_events").paginate(
            logGroupName=f"/aws/eks/{known['cluster']}/cluster",
            logStreamNamePrefix="kube-apiserver-audit-",
            startTime=int((created - timedelta(minutes=5)).timestamp() * 1000),
            endTime=int(now.timestamp() * 1000),
            filterPattern=pattern,
        ):
            for event in page.get("events", []):
                count += 1
                require(
                    count <= 10000
                    and event["logStreamName"].startswith("kube-apiserver-audit-")
                )
                value = json.loads(event["message"])
                if value.get("verb") in {"get", "list", "watch"}:
                    reads += 1
                    continue
                if event["eventId"] not in expected_events:
                    require(owner_dry_run(value, expected, owners, ended, now))
                    require(
                        value["auditID"] not in audit_ids
                        and event["eventId"] not in dry_run_events
                    )
                    audit_ids.add(value["auditID"])
                    dry_run_events.add(event["eventId"])
                    continue
                require(
                    event["eventId"] in expected_events and event["eventId"] not in seen
                )
                selected = expected_events[event["eventId"]]
                require(
                    hashlib.sha256(event["message"].encode()).hexdigest()
                    == selected["message_sha256"]
                )
                receipt = references[
                    (selected["plan_sha256"], selected["receipt_sha256"])
                ]
                identity = receipt["deployment_identity_verification"]
                ref = value.get("objectRef", {})
                extra = value.get("user", {}).get("extra", {})
                require(
                    ref.get("resource") == "configmaps"
                    and ref.get("namespace") == expected["namespace"]
                    and ref.get("name") == expected["name"]
                    and not ref.get("subresource")
                    and value.get("verb") == "patch"
                    and value.get("stage") == "ResponseComplete"
                    and value.get("responseStatus", {}).get("code") == 200
                    and value["auditID"] == selected["audit_id"]
                    and value["stageTimestamp"] == selected["time"]
                    and extra.get("canonicalArn") == [identity["expected_role_arn"]]
                    and extra.get("principalId") == [identity["expected_role_id"]]
                    and digest(value["user"]) == selected["actor_sha256"]
                    and ended
                    < instant(receipt["started_at"])
                    <= instant(value["requestReceivedTimestamp"])
                    <= instant(value["stageTimestamp"])
                    <= instant(identity["verified_at"])
                    <= now
                )
                uri = value["requestURI"]
                parsed = urlsplit(uri)
                require(not parsed.scheme and not parsed.netloc and not parsed.fragment)
                require(
                    parsed.path
                    == f"/api/v1/namespaces/{expected['namespace']}/configmaps/{expected['name']}"
                )
                require(
                    hashlib.sha256(uri.encode()).hexdigest()
                    == selected["request_uri_sha256"]
                )
                require(type(selected["dry_run"]) is bool)
                require(
                    parse_qs(parsed.query, strict_parsing=True)
                    == {
                        "fieldManager": ["superplane-installer"],
                        "fieldValidation": ["Strict"],
                        "force": ["false"],
                        "timeout": ["30s"],
                        **({"dryRun": ["All"]} if selected["dry_run"] else {}),
                    }
                )
                if not selected["dry_run"]:
                    require(
                        receipt["approved_pause_plan_sha256"] == selected["plan_sha256"]
                    )
                    require(
                        receipt["status"] == "verified-paused-for-image-maintenance"
                    )
                    require(
                        any(
                            r["kind"] == "ConfigMap"
                            and r["name"] == expected["name"]
                            and r["namespace"] == expected["namespace"]
                            and r["uid"] == expected["uid"]
                            for r in receipt["objects"]
                        )
                    )
                seen.add(event["eventId"])
        require(reads > 0 and seen == set(expected_events))
        require(read() == before and self.read_archive() == self.archive)
        return self.assumption
