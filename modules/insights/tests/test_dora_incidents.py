"""Source incident bytes -> CI hooks -> real admission -> sealed DORA read."""

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import test_deployment_runtime as storage_fixture
from dora_runtime import dora_router
from fastapi import FastAPI
from fastapi.testclient import TestClient
from insights.adapters import ci_evidence, report_evidence
from insights.adapters.deployment_evidence import normalize as deployment_normalize
from insights.adapters.repository_deployments import deployment_commit_record, repository_documents
from insights.datasets import dora, publisher, story_trace
from insights.integrations.ci import github_actions, gitlab_ci
from test_dora import WINDOW, record, ref
from upload_sessions import UploadSessions, upload_router


SCOPE = {"tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": "source-a"}
SUBJECT = {"source_connection_id": "source-a", "source_system": "github", "source_scope": "42"}


def deployment_rows(provider="github"):
    rows = []
    url, sha = "https://api.github.com/repos/example-org/example-repo", "a" * 40
    for index, at in ((1, "2026-11-02T00:00:00Z"), (2, "2026-11-03T00:00:00Z")):
        deployment = {"id": index, "sha": sha, "environment": "production", "created_at": at}
        native_commit = None
        if provider == "github":
            deployment.update(repository_url=url, url=url + "/deployments/" + str(index))
            status = {"id": index, "deployment_url": deployment["url"], "state": "success", "created_at": at}
            native_commit = {"sha": sha, "url": url + "/commits/" + sha,
                             "commit": {"committer": {"date": "2026-11-01T00:00:00Z"}}}
        else:
            status = {"id": index, "status": "success", "updated_at": at,
                      "deployable": {"id": index, "commit": {"id": sha, "committed_date": "2026-11-01T00:00:00Z"}}}
        native = {"provider": provider, "deployment": deployment, "status": status, "commit": native_commit,
                  "source_native_id": "42", "source_repository_url": url if provider == "github" else None}
        if not rows:
            rows.append(deployment_commit_record(native, **SCOPE))
        document, = repository_documents(deployment, status, **SCOPE, provider=provider,
            product_id="product-a", policy_revision="policy-1", observed_at="2026-11-20T00:00:00Z",
            source_native_id="42", source_repository_url=native["source_repository_url"], native_commit=native_commit)
        rows.extend(deployment_normalize(document, **SCOPE))
    rows.append(record("delivery_coverage", "deployments", **SCOPE, source_system=provider, environment="production",
        feed="deployments", start=WINDOW["start"], end=WINDOW["as_of"], complete=True, evidence_ref="coverage-deployments"))
    return rows


def report(provider="github"):
    return {"schema_version": "incident-report/1.0", "source_system": provider, "source_scope": "42",
            "subject_sha": "a" * 40, "run_id": "314", "run_attempt": 1, "job_id": "159",
            "environment": "production", "observed_at": "2026-11-20T00:00:00Z",
            "coverage": {"start": "2026-11-01T00:00:00Z", "end": "2026-11-20T00:00:00Z", "complete": True},
            "incidents": [{"incident_id": "incident-a", "started_at": "2026-11-02T01:00:00Z",
                           "restored_at": "2026-11-02T03:00:00Z",
                           "caused_by_deployment_ref": ref(deployment_rows(provider)[1])}]}


def metadata(document):
    content = json.dumps(document).encode()
    return {**SCOPE, **{key: document[key] for key in (
        "source_system", "source_scope", "subject_sha", "run_id", "run_attempt", "job_id")},
        "source_revision": "a" * 40, "policy_revision": "policy-1", "produced_at": document["observed_at"],
        "test_source_time": document["observed_at"], "selection": [],
        "tool": {"name": "incident-export", "version": "1", "config_revision": "reviewed-config"},
        "report": {"format": "incident-report", "artifact_id": "incidents.json", "version_id": hashlib.sha256(content).hexdigest(),
                   "sha256": hashlib.sha256(content).hexdigest()}}


def capture(document, **changes):
    context = metadata(document) | changes
    expected = {key: context[key] for key in (*report_evidence.IDENTITY, "source_system", "source_scope")}
    evidence, raw = report_evidence.capture(context, json.dumps(document).encode(), expected=expected)
    return evidence, raw, ci_evidence.normalize(evidence, **SCOPE)


def measure(records, provider="github"):
    return dora.report(deployment_rows(provider) + records, selected=SUBJECT | {"source_system": provider},
                       environment="production", **WINDOW)["metrics"]


class DoraIncidentTest(unittest.TestCase):
    def test_both_ci_hooks_retain_bytes_through_admission_publication_and_metric_read(self):
        for provider, hook, runner in (
            ("github", github_actions.publish_retained, {"GITHUB_ACTIONS": "true", "GITHUB_SHA": "a" * 40,
                "GITHUB_RUN_ID": "314", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_JOB": "159", "GITHUB_REPOSITORY_ID": "42"}),
            ("gitlab", gitlab_ci.publish_retained, {"GITLAB_CI": "true", "CI_COMMIT_SHA": "a" * 40,
                "CI_PIPELINE_ID": "314", "CI_JOB_ID": "159", "CI_PROJECT_ID": "42"}),
        ):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                native = storage_fixture.DeploymentPublicationTest()
                native.setUp()
                self.addCleanup(native.doCleanups)

                class Authority:
                    def authenticate(self, authorization):
                        return authorization, {"org_id": "tenant-a", "user_id": "publisher-a"}

                    def grant(self, token, actor, tenant, project, product, source, reference=None):
                        return (tenant, project, product, source) == ("tenant-a", "project-a", "product-a", "source-a")

                app = FastAPI()
                app.include_router(upload_router(UploadSessions(Authority(), native.sink, enabled=lambda: True)))
                app.include_router(dora_router(Authority(), native.sink, enabled=lambda: True))
                client = TestClient(app)
                prefix = "/engineering-insights/v2/projects/project-a"
                rows = deployment_rows(provider)
                raw_deployments = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
                session = client.post(prefix + "/upload-sessions", json={"product_id": "product-a",
                    "source_connection_id": "source-a", "source_revision": "deployment-r1", "policy_revision": "policy-1",
                    "idempotency_key": "deployments", "objects": [{"name": "deployments.jsonl",
                        "sha256": hashlib.sha256(raw_deployments).hexdigest(), "size": len(raw_deployments),
                        "record_count": len(rows), "media_type": "application/x-ndjson", "schema_version": "admission-v2"}]}).json()
                self.assertEqual(client.put(session["destinations"][0], content=raw_deployments).status_code, 204)
                finalized = client.post(prefix + "/upload-sessions/" + session["session_id"] + "/finalize")
                self.assertEqual(finalized.status_code, 201, finalized.text)
                document = report(provider)
                report_path, metadata_path = Path(directory) / "incidents.json", Path(directory) / "metadata.json"
                raw = json.dumps(document).encode()
                report_path.write_bytes(raw)
                metadata_path.write_text(json.dumps(metadata(document)))
                environment = {**runner, "INSIGHTS_CI_TENANT_ID": "tenant-a", "INSIGHTS_CI_PROJECT_ID": "project-a",
                    "INSIGHTS_CI_SOURCE_CONNECTION_ID": "source-a", "INSIGHTS_CI_PRODUCT_ID": "product-a",
                    "INSIGHTS_CI_ADMISSION_URL": "https://admission.example", "INSIGHTS_CI_TOKEN": "test-token"}
                receipt = hook(report_path, metadata_path, environment=environment, client=client)
                self.assertEqual(receipt, hook(report_path, metadata_path, environment=environment, client=client))
                ids = [item.stem for item in native.directory.rglob("uploads/manifests/*.json")]
                content, manifest = story_trace.build(native.storage, native.sink.bucket, native.sink,
                    tenant_id="tenant-a", project_id="project-a", product_id="product-a", admission_ids=ids, generation=1)
                raw_reports = [obj for admission in manifest["inputs"] for obj in admission["objects"]
                               if obj["schema_version"] == "report-evidence-v1"]
                self.assertEqual(len(raw_reports), 1)
                self.assertEqual(native.storage.get_object(Bucket=native.sink.bucket, Key=raw_reports[0]["key"])["Body"].read(), raw)
                publisher.store_dataset(native.storage, native.sink.bucket, native.sink, content=content, manifest=manifest)
                publisher.publish(native.storage, native.sink.bucket, native.sink, manifest=manifest, authorize=lambda _: True)
                answer = client.get("/internal/v2/dora", params={**SCOPE, "product_id": "product-a", "source_system": provider,
                    "source_scope": "42", "environment": "production", "start": WINDOW["start"], "end": WINDOW["end"]})
                self.assertEqual(answer.status_code, 200, answer.text)
                self.assertEqual([answer.json()["metrics"][key]["value"] for key in dora.METRICS], [0.2, 86400, 0.5, 7200])

    def test_missing_or_partial_incident_population_never_becomes_zero(self):
        document = report()
        document["incidents"] = []
        document["coverage"]["complete"] = False
        _, _, rows = capture(document)
        self.assertIsNone(measure(rows)["change_failure_rate"]["value"])
        document["coverage"]["complete"] = True
        _, _, rows = capture(document)
        self.assertEqual(measure(rows)["change_failure_rate"]["value"], 0)
        self.assertIsNone(measure(rows)["failed_deployment_recovery_time"]["value"])
        del document["coverage"]["complete"]
        evidence, raw, rows = capture(document)
        self.assertIsNone(raw)
        self.assertEqual(evidence["report_details"]["gaps"], ["malformed_report"])
        self.assertEqual([row["record_type"] for row in rows], ["source_evidence"])

    def test_foreign_links_invalid_time_and_duplicate_incidents_are_gaps(self):
        variants = []
        for key in SCOPE:
            document = report()
            document["incidents"][0]["caused_by_deployment_ref"][key] = "foreign"
            variants.append(document)
        document = report()
        document["incidents"][0]["restored_at"] = "2026-11-21T00:00:00Z"
        variants.append(document)
        document = report()
        document["incidents"][0]["started_at"] = "2026-10-31T00:00:00Z"
        variants.append(document)
        document = report()
        document["incidents"] *= 2
        variants.append(document)
        for document in variants:
            with self.subTest(report=document):
                evidence, raw, rows = capture(document)
                self.assertIsNone(raw)
                self.assertTrue(evidence["report_details"]["gaps"])
                self.assertEqual([row["record_type"] for row in rows], ["source_evidence"])

    def test_future_report_cannot_establish_coverage_before_its_observation(self):
        document = report()
        document["observed_at"] = "2026-11-21T00:00:00Z"
        _, _, rows = capture(document)
        metrics = measure(rows)
        self.assertIsNone(metrics["change_failure_rate"]["value"])
        self.assertIn("incident_coverage_incomplete", metrics["change_failure_rate"]["reasons"])

    def test_recovery_revision_replaces_open_incident_and_replays_do_not_double_count(self):
        unresolved = report()
        unresolved["observed_at"] = unresolved["coverage"]["end"] = "2026-11-19T00:00:00Z"
        unresolved["incidents"][0]["restored_at"] = None
        _, _, old = capture(unresolved)
        _, _, new = capture(report())
        self.assertIsNone(measure(old)["failed_deployment_recovery_time"]["value"])
        for rows in (old + new, new + old, old + new + copy.deepcopy(new)):
            metrics = measure(rows)
            self.assertEqual(metrics["change_failure_rate"]["value"], 0.5)
            self.assertEqual(metrics["failed_deployment_recovery_time"]["value"], 7200)

    def test_incident_link_to_later_success_status_uses_same_deployment(self):
        deployments = deployment_rows()
        later = deployments[1] | {"record_id": "later-status", "record_revision": "later", "observed_at": "2026-11-02T00:30:00Z"}
        document = report()
        document["incidents"][0]["caused_by_deployment_ref"] = ref(later)
        _, _, rows = capture(document)
        metrics = dora.report(deployments + [later] + rows, selected=SUBJECT, environment="production", **WINDOW)["metrics"]
        self.assertEqual(metrics["change_failure_rate"]["value"], 0.5)

    def test_incident_observations_cannot_be_attached_to_unavailable_or_other_report(self):
        evidence, _, _ = capture(report())
        for details in ({"gaps": ["report_missing"]}, {"descriptor": evidence["report_details"]["descriptor"] | {"format": "junit"}}):
            bad = copy.deepcopy(evidence)
            bad["report_details"].update(details)
            with self.assertRaises(ValueError):
                ci_evidence.normalize(bad, **SCOPE)

    def test_admission_rejects_tampered_projection_or_missing_incident_artifact(self):
        evidence, raw_report, rows = capture(report())
        variants = [copy.deepcopy(rows) for _ in range(3)]
        variants[0][1]["restored_at"] = "2026-11-02T02:00:00Z"
        variants[1][0]["incident_source_document"]["report_details"]["incident_report"]["incidents"][0]["restored_at"] = "2026-11-02T02:00:00Z"
        for index, changed in enumerate(variants):
            with self.subTest(variant=index):
                native = storage_fixture.DeploymentPublicationTest()
                native.setUp()
                self.addCleanup(native.doCleanups)

                class Authority:
                    def authenticate(self, token):
                        return token, {"org_id": "tenant-a", "user_id": "publisher-a"}

                    def grant(self, *args):
                        return True

                app = FastAPI()
                app.include_router(upload_router(UploadSessions(Authority(), native.sink, enabled=lambda: True)))
                client = TestClient(app)
                encoded = b"".join(json.dumps(row).encode() + b"\n" for row in changed)
                payloads = [encoded] + ([raw_report[1]] if index < 2 else [])
                objects = [{"name": "incidents.jsonl", "sha256": hashlib.sha256(encoded).hexdigest(), "size": len(encoded),
                            "record_count": len(changed), "media_type": "application/x-ndjson", "schema_version": "admission-v2"}]
                if index < 2:
                    objects.append({"name": "report.bin", "sha256": evidence["report"]["sha256"], "size": len(raw_report[1]),
                        "record_count": 0, "media_type": "application/json", "schema_version": "report-evidence-v1", "report": raw_report[0]})
                prefix = "/engineering-insights/v2/projects/project-a"
                session = client.post(prefix + "/upload-sessions", json={"product_id": "product-a", "source_connection_id": "source-a",
                    "source_revision": "a" * 40, "policy_revision": "policy-1", "idempotency_key": "tamper", "objects": objects}).json()
                for destination, content in zip(session["destinations"], payloads):
                    self.assertEqual(client.put(destination, content=content).status_code, 204)
                answer = client.post(prefix + "/upload-sessions/" + session["session_id"] + "/finalize")
                self.assertEqual(answer.status_code, 422, answer.text)
                self.assertEqual(answer.json()["detail"], "invalid_incident_evidence")
                self.assertFalse(list(native.directory.rglob("uploads/manifests/*.json")))


if __name__ == "__main__":
    unittest.main()
