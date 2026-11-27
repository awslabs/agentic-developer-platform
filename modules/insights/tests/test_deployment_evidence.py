"""Independent source envelopes and mounted admission checks for deployment evidence."""

import base64
import hashlib
import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import test_admission_contract as admission_contract
from test_admission_contract import PRODUCT, PROJECT, SOURCE, TENANT
from test_admission_contract import BASE, declaration


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
from insights.adapters import ci_evidence, deployment_evidence, repository_deployments
from insights.scripts.publish_ci_evidence import publish, publish_native_action, publish_retained_argocd
import upload_sessions
from s3_admission import S3Admission
from test_lineage_export import FixtureSource, WHEN
from lineage_export import LineageS3


def observed(attempt_id, status, started_at, finished_at):
    payload = {"status": status, "observed_at": finished_at,
               "artifact_digest": "sha256:" + "d" * 64}
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {
        "schema_version": "deployment-evidence-v1", "kind": "deployment",
        "tenant_id": TENANT, "project_id": PROJECT, "source_connection_id": SOURCE,
        "source_revision": "source-fixed-1", "policy_revision": "policy-fixed-1",
        "produced_at": "2026-11-01T12:30:00Z", "deployment_id": "delivery-1",
        "attempt_id": attempt_id, "service": "example-api", "environment": "dev-east",
        "classification": "development", "started_at": started_at, "finished_at": finished_at,
        "receipt": {"version_id": attempt_id + "-v1", "sha256": digest, "observer": "runtime-observer",
                    "payload": payload},
    }


class DeploymentEvidenceTests(unittest.TestCase):
    setUp = admission_contract.AdmissionContractTests.setUp
    restart = admission_contract.AdmissionContractTests.restart
    request = admission_contract.AdmissionContractTests.request
    start = admission_contract.AdmissionContractTests.start
    uploaded = admission_contract.AdmissionContractTests.uploaded
    manifest = admission_contract.AdmissionContractTests.manifest

    def deployment_bytes(self, document=None):
        document = document or observed("A1", "Failed", "2026-11-01T10:00:00Z", "2026-11-01T10:03:00Z")
        row = deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                             source_connection_id=SOURCE)[0]
        return json.dumps(row, sort_keys=True).encode() + b"\n"

    def assert_uncommitted(self, session_id):
        self.assertIsNone(self.manifest(session_id))
        self.assertIn(self.request("GET", BASE + f"/admissions/{session_id}").status_code, (403, 404))
        self.assertEqual(list(Path(self.directory.name).rglob("manifests/*.json")), [])
        self.assertEqual(list(Path(self.directory.name).rglob("objects/*/*")), [])

    def test_observed_attempts(self):
        envelopes = [observed("A1", "Failed", "2026-11-01T10:00:00Z", "2026-11-01T10:03:00Z"),
                     observed("A2", "Succeeded", "2026-11-01T11:00:00Z", "2026-11-01T11:04:00Z")]
        with TestClient(self.app, base_url="http://test", headers={"Authorization": "Bearer accepted"}) as client:
            receipts = [publish(item, base_url="https://gateway.example", token="accepted",
                                product_id=PRODUCT, client=client) for item in envelopes]
        manifests = [self.manifest(item["admission_id"])[0] for item in receipts]
        committed = [self.storage.get_object(Bucket="example-bucket", Key=manifest["objects"][0]["key"])
                     ["Body"].read() for manifest in manifests]
        attempts = [json.loads(data) for data in committed]
        self.assertEqual([(row["attempt_id"], row["original_status"], row["outcome"],
                           row["started_at"], row["finished_at"], row["environment"],
                           row["artifact_digest"]) for row in attempts], [
            ("A1", "Failed", "failed", "2026-11-01T10:00:00Z", "2026-11-01T10:03:00Z",
             "dev-east", "sha256:" + "d" * 64),
            ("A2", "Succeeded", "succeeded", "2026-11-01T11:00:00Z", "2026-11-01T11:04:00Z",
             "dev-east", "sha256:" + "d" * 64),
        ])
        self.assertEqual([row["record_revision"] for row in attempts], ["A1-v1", "A2-v1"])
        self.assertEqual([row["receipt_sha256"] for row in attempts],
                         [item["receipt"]["sha256"] for item in envelopes])
        self.assertEqual([manifest["record_count"] for manifest in manifests], [1, 1])
        self.assertNotEqual(receipts[0]["admission_id"], receipts[1]["admission_id"])

    def test_incomplete_evidence(self):
        absent = observed("A3", "Succeeded", "2026-11-01T12:00:00Z", "2026-11-01T12:05:00Z")
        absent["receipt"] = None
        missing_digest = observed("A4", "Succeeded", "2026-11-01T13:00:00Z", "2026-11-01T13:05:00Z")
        missing_digest["receipt"]["payload"]["artifact_digest"] = None
        missing_digest["receipt"]["sha256"] = hashlib.sha256(json.dumps(
            missing_digest["receipt"]["payload"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        contradictory = observed("A5", "Succeeded", "2026-11-01T14:00:00Z", "2026-11-01T14:05:00Z")
        contradictory["claimed_status"] = "Failed"
        contradictory["claimed_artifact_digest"] = "sha256:" + "e" * 64
        rows = [deployment_evidence.normalize(item, tenant_id=TENANT, project_id=PROJECT,
                                               source_connection_id=SOURCE)[0]
                for item in (absent, missing_digest, contradictory)]
        self.assertEqual([(item["outcome"], item["artifact_digest"], item["gaps"])
                          for item in rows], [
            ("unknown", None, ["observed_receipt_missing", "build_ref_missing", "commit_ref_missing"]),
            ("succeeded", None, ["artifact_digest_missing", "build_ref_missing", "commit_ref_missing"]),
            ("unknown", None, ["receipt_status_conflict", "receipt_artifact_conflict",
                               "build_ref_missing", "commit_ref_missing"]),
        ])
        self.assertEqual([item["classification"] for item in rows], ["development"] * 3)
        self.assertFalse(any("incident" in item or "story_id" in item for item in rows))

    def test_ci_is_not_deployment(self):
        ci_document = self.ci_document()
        with self.assertRaises(ValueError):
            deployment_evidence.normalize(ci_document, tenant_id=TENANT, project_id=PROJECT,
                                          source_connection_id=SOURCE)
        self.assertIsNone(ci_evidence.normalize(ci_document, tenant_id=TENANT, project_id=PROJECT,
                                                source_connection_id=SOURCE)[-1]["deployment"])

    def test_missing_digest(self):
        document = observed("A6", "Failed", "2026-11-01T15:00:00Z", "2026-11-01T15:05:00Z")
        document["receipt"]["payload"].pop("artifact_digest")
        document["receipt"]["sha256"] = hashlib.sha256(json.dumps(
            document["receipt"]["payload"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        row = deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                            source_connection_id=SOURCE)[0]
        self.assertEqual((row["original_status"], row["outcome"], row["artifact_digest"], row["gaps"]),
                         ("Failed", "failed", None, ["artifact_digest_missing", "build_ref_missing",
                                                   "commit_ref_missing"]))

    def test_contradictory_receipt(self):
        document = observed("A7", "Succeeded", "2026-11-01T16:00:00Z", "2026-11-01T16:05:00Z")
        document["claimed_status"] = "Failed"
        row = deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                            source_connection_id=SOURCE)[0]
        self.assertEqual((row["original_status"], row["outcome"], row["gaps"]),
                         ("Succeeded", "unknown", ["receipt_status_conflict", "build_ref_missing",
                                                   "commit_ref_missing"]))

    @staticmethod
    def ci_document():
        return {"schema_version": "source-evidence-v1", "kind": "ci", "tenant_id": TENANT,
                "project_id": PROJECT, "source_connection_id": SOURCE,
                "source_revision": "source-fixed-1", "policy_revision": "policy-fixed-1",
                "produced_at": "2026-11-01T12:30:00Z", "subject_sha": "a" * 40,
                "test_source_time": "2026-11-01T12:30:00Z", "run_id": "run-1", "run_attempt": 1,
                "report": {"artifact_id": "ci-run", "version_id": "v1", "sha256": "f" * 64},
                "selection": ["ci-test"], "results": [{"test_id": "ci-test", "attempt": 1,
                                                      "outcome": "passed"}]}

    def test_legacy_v1_not_promoted(self):
        document = self.ci_document()
        document["deployment"] = {"environment": "production"}
        rows = ci_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                     source_connection_id=SOURCE)
        self.assertEqual(rows[-1]["deployment"], {"environment": "production"})
        self.assertTrue(all(row["record_type"] != "deployment_attempt" for row in rows))
        with self.assertRaises(ValueError):
            deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                          source_connection_id=SOURCE)

    def test_denied_evidence(self):
        row = json.loads(self.deployment_bytes())
        row["lineage_ref"]["source_connection_id"] = "example.foreign"
        content = json.dumps(row).encode() + b"\n"
        session = self.start(content)
        self.assertEqual(session.status_code, 201, session.text)
        self.uploaded(session, content)
        session_id = session.json()["session_id"]
        self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize").status_code, 403)
        self.assert_uncommitted(session_id)

    def test_revoked_source(self):
        content = self.deployment_bytes()
        session = self.start(content)
        self.uploaded(session, content)
        session_id = session.json()["session_id"]
        self.gateway.bindings = []
        self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize").status_code, 403)
        self.assert_uncommitted(session_id)
        self.gateway.bindings = [{"status": "healthy", "selection": {"connection_ref": {"id": SOURCE}}}]
        self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize").status_code, 403)

    def test_modified_bytes_and_forged_record(self):
        content = self.deployment_bytes()
        altered = content.replace(b"dev-east", b"dev-west")
        session = self.start(content)
        self.assertEqual(self.request("PUT", session.json()["destinations"][0], content=altered).status_code, 204)
        session_id = session.json()["session_id"]
        self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize").status_code, 422)
        self.assert_uncommitted(session_id)

        row = json.loads(content)
        row["outcome"] = "succeeded"
        forged = json.dumps(row).encode() + b"\n"
        payload = declaration(forged)
        payload["idempotency_key"] = "forged-record"
        session = self.start(forged, payload=payload)
        self.uploaded(session, forged)
        session_id = session.json()["session_id"]
        self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize").status_code, 422)
        self.assert_uncommitted(session_id)

    def test_expired_session(self):
        content = self.deployment_bytes()
        session = self.start(content)
        self.uploaded(session, content)
        session_id = session.json()["session_id"]
        with patch.object(upload_sessions, "datetime", wraps=datetime) as frozen:
            frozen.now.return_value = datetime.now(UTC) + timedelta(minutes=16)
            self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize").status_code, 422)
        self.assert_uncommitted(session_id)

    def test_replay_correction(self):
        first = observed("A1", "Failed", "2026-11-01T10:00:00Z", "2026-11-01T10:03:00Z")
        content = self.deployment_bytes(first)
        payload = declaration(content)
        payload["idempotency_key"] = deployment_evidence.identity_key(first)
        session = self.start(content, payload=payload)
        self.uploaded(session, content)
        session_id = session.json()["session_id"]
        path = BASE + f"/upload-sessions/{session_id}/finalize"
        original = S3Admission._put

        def lost_response(sink, key, data, **condition):
            if "/manifests/" in key:
                raise RuntimeError("lost response after durable state commit")
            return original(sink, key, data, **condition)

        with patch.object(S3Admission, "_put", lost_response):
            self.assertEqual(self.request("POST", path).status_code, 500)
        pending_state = self.sink.upload_session(TENANT, PROJECT, session_id)[0]
        self.assertEqual(self.sink.upload_state(pending_state), "admitted")
        durable = self.manifest(session_id)[0]
        self.assertEqual(durable["record_count"], 1)
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, SOURCE, PRODUCT)[0], None)
        self.restart()
        replay = self.request("POST", path)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), durable["receipt"])
        self.assertEqual(self.request("GET", BASE + f"/admissions/{session_id}").json(), durable["receipt"])

        corrected = observed("A1", "Succeeded", "2026-11-01T10:00:00Z", "2026-11-01T10:06:00Z")
        corrected["receipt"]["version_id"] = "A1-v2"
        corrected["predecessor_revision"] = "A1-v1"
        with TestClient(self.app, base_url="http://test", headers={"Authorization": "Bearer accepted"}) as client:
            correction_receipt = publish(corrected, base_url="https://gateway.example", token="accepted",
                                         product_id=PRODUCT, client=client)
        self.assertNotEqual(session_id, correction_receipt["admission_id"])
        prior_manifest = self.manifest(session_id)[0]
        new_manifest = self.manifest(correction_receipt["admission_id"])[0]
        prior_bytes = self.storage.get_object(Bucket="example-bucket", Key=prior_manifest["objects"][0]["key"])["Body"].read()
        new_bytes = self.storage.get_object(Bucket="example-bucket", Key=new_manifest["objects"][0]["key"])["Body"].read()
        self.assertEqual(prior_bytes, content)
        self.assertEqual([(json.loads(data)["record_revision"], json.loads(data)["outcome"],
                           json.loads(data)["predecessor_revision"]) for data in (prior_bytes, new_bytes)],
                         [("A1-v1", "failed", None), ("A1-v2", "succeeded", "A1-v1")])
        self.assertEqual([manifest["record_count"] for manifest in (prior_manifest, new_manifest)], [1, 1])
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, SOURCE, PRODUCT)[0], None)
        self.assertEqual(len(list(Path(self.directory.name).rglob("manifests/*.json"))), 2)

    def test_changed_identity_conflict(self):
        first = observed("A1", "Failed", "2026-11-01T10:00:00Z", "2026-11-01T10:03:00Z")
        with TestClient(self.app, base_url="http://test", headers={"Authorization": "Bearer accepted"}) as client:
            receipt = publish(first, base_url="https://gateway.example", token="accepted",
                              product_id=PRODUCT, client=client)
        changed = observed("A1", "Succeeded", "2026-11-01T10:00:00Z", "2026-11-01T10:04:00Z")
        content = self.deployment_bytes(changed)
        payload = declaration(content)
        payload["idempotency_key"] = deployment_evidence.identity_key(changed)
        self.assertEqual(self.start(content, payload=payload).status_code, 409)
        self.assertEqual(self.manifest(receipt["admission_id"])[0]["receipt"], receipt)
        self.assertEqual(len(list(Path(self.directory.name).rglob("manifests/*.json"))), 1)

        changed["receipt"]["version_id"] = "A1-v2"
        changed["predecessor_revision"] = "absent-v1"
        content = self.deployment_bytes(changed)
        payload = declaration(content)
        payload["idempotency_key"] = deployment_evidence.identity_key(changed)
        session = self.start(content, payload=payload)
        self.uploaded(session, content)
        session_id = session.json()["session_id"]
        self.assertEqual(self.request("POST", BASE + f"/upload-sessions/{session_id}/finalize").status_code, 422)
        self.assertIsNone(self.manifest(session_id))

    @staticmethod
    def gateway_action():
        item = next(value for value in FixtureSource().items if value["record_id"] == "deploy-action")
        item.update(tenant_id=TENANT, project_id=PROJECT, product_id=PRODUCT)
        item["payload"]["detail"]["deployment_receipt"].update({
            "observed_at": WHEN,
            "components": [{"component": "example-api", "actual_revision": "a" * 40,
                            "image_digest": "sha256:" + "d" * 64, "healthy": True,
                            "environment": "dev", "observed_at": WHEN}],
        })
        return item

    def test_native_gateway_receipt(self):
        action = self.gateway_action()
        lineage = LineageS3(self.storage, "example-bucket", "example-key")
        lineage.admit_source(action)
        retained, = Path(self.directory.name).rglob("sources/type=action/id=deploy-action/revision=*.json")
        selected = json.loads(retained.read_text())
        with TestClient(self.app, base_url="http://test", headers={"Authorization": "Bearer accepted"}) as client:
            receipt, = publish_native_action(selected, source_connection_id=SOURCE,
                                             policy_revision="policy-fixed-1",
                                             base_url="https://gateway.example", token="accepted",
                                             product_id=PRODUCT, client=client)
        manifest = self.manifest(receipt["admission_id"])[0]
        committed = self.storage.get_object(Bucket="example-bucket", Key=manifest["objects"][0]["key"])["Body"].read()
        row = json.loads(committed)
        self.assertEqual((row["deployment_id"], row["attempt_id"], row["service"],
                          row["outcome"], row["artifact_digest"], row["classification"],
                          row["actual_revision"]),
                         ("deploy-1", "deploy-action:example-api", "example-api", "succeeded",
                          "sha256:" + "d" * 64, "development", "a" * 40))
        self.assertEqual(json.loads(row["environment"]), [{
            "provider": "aws", "account_id": "123456789012", "region": "us-east-1",
            "resource_kind": "eks-namespace", "resource_id": "example-cluster/example-namespace"}])
        self.assertEqual(row["native_sha256"], hashlib.sha256(json.dumps(selected, sort_keys=True,
                                                                         separators=(",", ":")).encode()).hexdigest())
        self.assertEqual(manifest["receipt"], receipt)

    def test_ci_06_01(self):
        repository_url = "https://api.github.com/repos/example-org/service"
        deployment = {"id": 91, "repository_url": repository_url,
                      "url": repository_url + "/deployments/91", "environment": "development",
                      "sha": "a" * 40, "created_at": "2026-11-01T10:00:00Z"}
        statuses = [
            {"id": 101, "deployment_url": deployment["url"], "state": "failure", "created_at": "2026-11-01T10:02:00Z"},
            {"id": 102, "deployment_url": deployment["url"], "state": "success", "created_at": "2026-11-01T10:05:00Z"},
        ]
        documents = [repository_deployments.repository_documents(
            deployment, status, provider="github", source_native_id="42", tenant_id=TENANT,
            project_id=PROJECT, product_id=PRODUCT, source_connection_id=SOURCE, source_repository_url=repository_url,
            policy_revision="policy-fixed-1", observed_at="2026-11-01T10:10:00Z",
        )[0] for status in statuses]
        with TestClient(self.app, base_url="http://test", headers={"Authorization": "Bearer accepted"}) as client:
            receipts = [publish(document, base_url="https://gateway.example", token="accepted",
                                product_id=PRODUCT, client=client) for document in documents]
        attempts = []
        for receipt in receipts:
            manifest = self.manifest(receipt["admission_id"])[0]
            native = self.storage.get_object(Bucket="example-bucket", Key=manifest["objects"][0]["key"])["Body"].read()
            attempts.append(json.loads(native))
        self.assertEqual([(row["native_status_id"], row["original_status"], row["outcome"],
                           row["observed_at"], row["observation_basis"], row["target_verified_outcome"])
                          for row in attempts], [
            ("101", "failure", "failed", "2026-11-01T10:02:00Z", "source_reported", "unknown"),
            ("102", "success", "succeeded", "2026-11-01T10:05:00Z", "source_reported", "unknown"),
        ])
        self.assertEqual({row["record_revision"] for row in attempts}, {document["source_revision"] for document in documents})
        for row in attempts:
            self.assertEqual((row["deployment_id"], row["environment"], row["source_commit"]), ("91", "development", "a" * 40))
            self.assertIsNone(row["artifact_digest"])
            self.assertIsNone(row["actual_revision"])
            self.assertIsNone(row["classification"])
            self.assertTrue({"target_verification_missing", "artifact_digest_missing", "classification_missing",
                             "build_ref_missing", "commit_ref_missing"} <= set(row["gaps"]))

        retained, = deployment_evidence.native_documents(self.gateway_action(), source_connection_id=SOURCE,
                                                          policy_revision="policy-fixed-1")
        verified = deployment_evidence.normalize(retained, tenant_id=TENANT, project_id=PROJECT,
                                                 source_connection_id=SOURCE)[0]
        self.assertEqual((verified["observer"], verified["outcome"], verified["artifact_digest"]),
                         ("adp.delivery", "succeeded", "sha256:" + "d" * 64))
        self.assertNotIn("target_verification_missing", verified["gaps"])

    def test_ci_06_03(self):
        deployment = {"id": 220, "environment": {"name": "development"},
                      "created_at": "2026-11-01T11:00:00Z", "sha": "a" * 40}
        detail = {**deployment, "status": "success", "updated_at": "2026-11-01T11:05:00Z",
                  "deployable": {"id": 301, "status": "success"}}
        context = {"provider": "gitlab", "source_native_id": "5", "tenant_id": TENANT,
                   "project_id": PROJECT, "product_id": PRODUCT, "source_connection_id": SOURCE,
                   "policy_revision": "policy-fixed-1", "observed_at": "2026-11-01T11:10:00Z"}
        document, = repository_deployments.repository_documents(deployment, detail, **context)
        row, = deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                             source_connection_id=SOURCE)
        self.assertEqual((row["observer"], row["native_job_id"], row["outcome"], row["target_verified_outcome"]),
                         ("gitlab", "301", "succeeded", "unknown"))
        self.assertIsNone(row["commit_ref"])
        self.assertTrue({"target_verification_missing", "classification_missing", "build_ref_missing"} <= set(row["gaps"]))
        unobserved, = repository_deployments.repository_documents(deployment, None, **context)
        self.assertIsNone(unobserved["receipt"])
        gap_row, = deployment_evidence.normalize(unobserved, tenant_id=TENANT, project_id=PROJECT,
                                                 source_connection_id=SOURCE)
        self.assertEqual((gap_row["outcome"], gap_row["observation_basis"], gap_row["target_verified_outcome"]),
                         ("unknown", "source_unobserved", "unknown"))
        self.assertTrue({"source_status_missing", "target_verification_missing"} <= set(gap_row["gaps"]))
        with self.assertRaisesRegex(ValueError, "foreign project"):
            repository_deployments.repository_documents(deployment, {**detail, "project_id": 6}, **context)
        with self.assertRaisesRegex(ValueError, "foreign project"):
            repository_deployments.repository_documents(deployment, {**detail, "id": 221}, **context)
        github_url = "https://api.github.com/repos/example-org/service"
        github_deployment = {"id": 91, "repository_url": github_url, "url": github_url + "/deployments/91"}
        with self.assertRaisesRegex(ValueError, "foreign deployment status"):
            repository_deployments.repository_documents(
                github_deployment, {"id": 101, "deployment_url": github_url + "/deployments/90",
                                    "state": "success", "created_at": "2026-11-01T11:05:00Z"},
                **{**context, "provider": "github", "source_native_id": "42", "source_repository_url": github_url},
            )
        tampered = {**document, "native_item_b64": base64.b64encode(b'{}').decode()}
        with self.assertRaisesRegex(ValueError, "invalid retained deployment source"):
            deployment_evidence.normalize(tampered, tenant_id=TENANT, project_id=PROJECT,
                                          source_connection_id=SOURCE)
        with self.assertRaises(ValueError):
            deployment_evidence.normalize(self.ci_document(), tenant_id=TENANT, project_id=PROJECT,
                                          source_connection_id=SOURCE)

    def test_repository_status_revision_replay(self):
        repository_url = "https://api.github.com/repos/example-org/service"
        deployment = {"id": 91, "repository_url": repository_url,
                      "url": repository_url + "/deployments/91", "created_at": "2026-11-01T10:00:00Z"}
        status = {"id": 101, "deployment_url": deployment["url"], "state": "failure", "created_at": "2026-11-01T10:02:00Z"}
        context = {"provider": "github", "source_native_id": "42", "tenant_id": TENANT,
                   "project_id": PROJECT, "product_id": PRODUCT, "source_connection_id": SOURCE,
                   "source_repository_url": repository_url,
                   "policy_revision": "policy-fixed-1", "observed_at": "2026-11-01T11:00:00Z"}
        original, = repository_deployments.repository_documents(deployment, status, **context)
        repeated, = repository_deployments.repository_documents(deployment, dict(status), **context)
        changed, = repository_deployments.repository_documents(deployment, {**status, "state": "success"}, **context)
        self.assertEqual(deployment_evidence.identity_key(original), deployment_evidence.identity_key(repeated))
        self.assertNotEqual(deployment_evidence.identity_key(original), deployment_evidence.identity_key(changed))
        self.assertNotEqual(original["attempt_id"], changed["attempt_id"])
        self.assertEqual([document["native_status_id"] for document in (original, changed)], ["101", "101"])
        with TestClient(self.app, base_url="http://test", headers={"Authorization": "Bearer accepted"}) as client:
            receipts = [publish(document, base_url="https://gateway.example", token="accepted",
                                product_id=PRODUCT, client=client) for document in (original, repeated, changed)]
        self.assertEqual(receipts[0], receipts[1])
        self.assertNotEqual(receipts[0]["admission_id"], receipts[2]["admission_id"])
        self.assertEqual(len(list(Path(self.directory.name).rglob("manifests/*.json"))), 2)
        committed = []
        for receipt in (receipts[0], receipts[2]):
            manifest = self.manifest(receipt["admission_id"])[0]
            content = self.storage.get_object(Bucket="example-bucket", Key=manifest["objects"][0]["key"])["Body"].read()
            committed.append(json.loads(content))
        self.assertEqual([row["native_status_id"] for row in committed], ["101", "101"])
        self.assertEqual([row["original_status"] for row in committed], ["failure", "success"])

    def test_native_dispatch_never_proves_deployment(self):
        action = self.gateway_action()
        action["payload"]["action_kind"] = "deployment"
        self.assertEqual(deployment_evidence.native_documents(action, source_connection_id=SOURCE,
                                                               policy_revision="policy-fixed-1"), [])
        action["payload"]["action_kind"] = "deployment_verification"
        action["payload"]["detail"]["deployment_receipt"]["delivery_complete"] = False
        document, = deployment_evidence.native_documents(action, source_connection_id=SOURCE,
                                                          policy_revision="policy-fixed-1")
        row = deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                            source_connection_id=SOURCE)[0]
        self.assertEqual((row["outcome"], row["artifact_digest"]), ("unknown", None))
        self.assertIn("historical_membership_unknown", row["gaps"])

    def test_qualified_links_and_missing_source_proof(self):
        document = observed("A8", "Succeeded", "2026-11-01T18:00:00Z", "2026-11-01T18:05:00Z")
        document["commit_ref"] = "a" * 40
        with self.assertRaises(ValueError):
            deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                          source_connection_id=SOURCE)
        reference = {"tenant_id": TENANT, "project_id": PROJECT,
                     "source_connection_id": "other.connection", "record_type": "commit",
                     "record_id": "repo/commit-a", "record_revision": "a" * 40}
        document["commit_ref"] = reference
        with self.assertRaisesRegex(ValueError, "cross-source"):
            deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                          source_connection_id=SOURCE)
        document["commit_ref"] = {**reference, "source_connection_id": SOURCE,
                                  "record_revision": "latest"}
        with self.assertRaises(ValueError):
            deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                          source_connection_id=SOURCE)
        document["commit_ref"]["record_revision"] = "a" * 40
        document["commit_ref"]["record_type"] = "build"
        with self.assertRaisesRegex(ValueError, "wrong record type"):
            deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                          source_connection_id=SOURCE)
        document["commit_ref"]["record_type"] = "commit"
        row = deployment_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                            source_connection_id=SOURCE)[0]
        self.assertEqual(row["commit_ref"], document["commit_ref"])
        self.assertEqual(row["build_ref"], None)
        self.assertIn("build_ref_missing", row["gaps"])

        native, = deployment_evidence.native_documents(self.gateway_action(), source_connection_id=SOURCE,
                                                        policy_revision="policy-fixed-1")
        native_row = deployment_evidence.normalize(native, tenant_id=TENANT, project_id=PROJECT,
                                                   source_connection_id=SOURCE)[0]
        self.assertEqual((native_row["commit_ref"], native_row["build_ref"]), (None, None))
        self.assertEqual((native_row["gitops_revision"], native_row["requested_image_tag"]), (None, None))
        self.assertTrue({"commit_ref_missing", "build_ref_missing"} <= set(native_row["gaps"]))

    def test_retained_argocd_preserves_outcomes_without_artifact_or_environment(self):
        snapshots = []
        for attempt, phase in (("A1", "Failed"), ("A2", "Succeeded")):
            application = {"metadata": {"name": "example-api"}, "spec": {"project": "example-team"},
                           "status": {"history": [{"revision": "gitops-old"}],
                                      "summary": {"images": ["example/api:dev"]},
                                      "operationState": {"id": attempt, "phase": phase,
                                                         "startedAt": "2026-11-01T10:00:00Z",
                                                         "finishedAt": "2026-11-01T10:03:00Z",
                                                         "syncResult": {"revision": "b" * 40}}}}
            raw = json.dumps(application).encode()
            snapshots.append({"Kind": "sync_operation", "ID": "example-api", "Title": "example-api",
                              "Revision": hashlib.sha256(raw).hexdigest(),
                              "Raw": base64.b64encode(raw).decode(), "Private": True})
        with TestClient(self.app, base_url="http://test", headers={"Authorization": "Bearer accepted"}) as client:
            receipts = [publish_retained_argocd(record, tenant_id=TENANT, project_id=PROJECT,
                                                 product_id=PRODUCT, source_connection_id=SOURCE,
                                                 policy_revision="policy-fixed-1", observed_at="2026-11-01T12:00:00Z",
                                                 base_url="https://gateway.example", token="accepted",
                                                 client=client)[0] for record in snapshots]
        rows = [json.loads(self.storage.get_object(Bucket="example-bucket", Key=self.manifest(
            item["admission_id"])[0]["objects"][0]["key"])["Body"].read()) for item in receipts]
        self.assertEqual([(row["attempt_id"], row["original_status"], row["outcome"],
                           row["gitops_revision"], row["artifact_digest"], row["environment"],
                           row["classification"], row["requested_image_tag"]) for row in rows],
                         [("A1", "Failed", "failed", "b" * 40, None, None, None, None),
                          ("A2", "Succeeded", "succeeded", "b" * 40, None, None, None, None)])
        for row in rows:
            self.assertTrue({"artifact_digest_missing", "application_digest_unobserved",
                             "environment_unclassified", "build_ref_missing",
                             "commit_ref_missing"} <= set(row["gaps"]))
        release_manifest = {"artifact": {"sha256": "f" * 64}, "workflow_revision": "a" * 40}
        self.assertEqual(deployment_evidence.native_documents(release_manifest, source_connection_id=SOURCE,
                                                               policy_revision="policy-fixed-1"), [])
        self.assertEqual(deployment_evidence.argocd_documents(release_manifest, tenant_id=TENANT,
                                                               project_id=PROJECT, product_id=PRODUCT,
                                                               source_connection_id=SOURCE,
                                                               policy_revision="policy-fixed-1",
                                                               observed_at="2026-11-01T12:00:00Z"), [])
