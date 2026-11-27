"""Native deployment export -> real admission -> sealed history -> DORA route."""
import unittest

import test_deployment_runtime as deployment_fixture
from deployment_runtime import records
from dora_runtime import dora_router
from fastapi import FastAPI
from fastapi.testclient import TestClient
from insights.adapters.deployment_evidence import normalize
from insights.adapters.repository_deployments import (
    deployment_commit_record,
    repository_documents,
)
from insights.datasets import publisher, story_trace


class DoraCollectionTest(unittest.TestCase):
    def setUp(self):
        self.native = deployment_fixture.DeploymentPublicationTest()
        self.native.setUp()
        self.addCleanup(self.native.doCleanups)
        self.native.scope["window"] = {"start": "2026-11-01T00:00:00Z", "end": "2026-11-20T00:00:00Z"}
        self.native.scope["deployment_coverage"] = {"complete": True, "policy_revision": "1"}
        self.commit = {"sha": "a" * 40, "url": "https://api.github.com/repos/example-org/example-repo/commits/" + "a" * 40,
                       "commit": {"committer": {"date": "2026-10-31T00:00:00Z"}}}

    def test_real_admission_and_publication_supply_frequency_and_commit_sample(self):
        result = self.native.publish(self.native.body(native_commit=self.commit))
        self.assertEqual(result.status_code, 200, result.text)
        # These manifests were created by the actual upload admission path.
        ids = [p.stem for p in self.native.directory.rglob("uploads/manifests/*.json")]
        self.assertEqual(len(ids), 3)
        content, manifest = story_trace.build(self.native.storage, self.native.sink.bucket, self.native.sink,
            tenant_id="tenant-a", project_id="project-a", product_id="product-a", admission_ids=ids, generation=1)
        publisher.store_dataset(self.native.storage, self.native.sink.bucket, self.native.sink, content=content, manifest=manifest)
        publisher.publish(self.native.storage, self.native.sink.bucket, self.native.sink, manifest=manifest, authorize=lambda _: True)

        class Authority:
            def authenticate(self, token):
                return token, {"org_id": "tenant-a"}

            def grant(self, token, actor, tenant, project, product, source, reference):
                return (tenant, project, product, source, reference) == (
                    "tenant-a", "project-a", "product-a", "source-a", {"record_type": "repository", "record_id": "42"})

        app = FastAPI()
        app.include_router(dora_router(Authority(), self.native.sink, enabled=lambda: True))
        answer = TestClient(app).get("/internal/v2/dora", params={
            "tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
            "source_connection_id": "source-a", "source_scope": "42", "source_system": "github",
            "start": "2026-11-01T00:00:00Z", "end": "2026-11-11T00:00:00Z", "environment": "development"})
        self.assertEqual(answer.status_code, 200, answer.text)
        body = answer.json()
        self.assertEqual(body["metrics"]["deployment_frequency"]["value"], 0.1)
        self.assertEqual(body["metrics"]["lead_time_for_changes"]["value"], 122700)
        self.assertIsNone(body["metrics"]["change_failure_rate"]["value"])
        self.assertFalse(body["production_qualified"])
        self.assertEqual(self.native.publish(self.native.body(native_commit=self.commit)).json(), result.json())

    def test_missing_or_partial_native_coverage_does_not_manufacture_population(self):
        for authority in ({}, {"complete": False, "policy_revision": "1"}):
            self.native.scope["deployment_coverage"] = authority
            body = self.native.body(native_commit=self.commit)
            prepared = records(body["pages"], self.native.scope, self.native.source, body["generation"])
            self.assertEqual([r["record_type"] for r, _ in prepared], ["deployment_attempt", "deployment_attempt"])

    def test_foreign_commit_cannot_reach_admission(self):
        self.commit["sha"] = "b" * 40
        result = self.native.publish(self.native.body(native_commit=self.commit))
        self.assertEqual(result.status_code, 422, result.text)
        self.assertFalse(list(self.native.directory.rglob("uploads/manifests/*.json")))

    def test_gitlab_native_commit_is_bound_to_deployed_sha(self):
        native = {"provider": "gitlab", "source_native_id": "42", "source_repository_url": None,
            "deployment": {"id": 1, "sha": "b" * 40, "created_at": "2026-11-01T00:00:00Z", "environment": {"name": "staging"}},
            "status": {"id": 1, "status": "success", "updated_at": "2026-11-01T01:00:00Z",
                       "deployable": {"id": 2, "commit": {"id": "b" * 40, "committed_date": "2026-10-31T12:00:00+00:00"}}}}
        scope = {"tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": "source-a"}
        commit = deployment_commit_record(native, **scope)
        document, = repository_documents(native["deployment"], native["status"], **scope,
            provider="gitlab", source_native_id="42", product_id="product-a", policy_revision="1", observed_at="2026-11-01T01:00:00Z")
        deployment, = normalize(document, **scope)
        self.assertEqual(deployment["commit_ref"]["record_revision"], commit["record_revision"])
        native["status"]["deployable"]["commit"]["id"] = "c" * 40
        with self.assertRaises(ValueError):
            deployment_commit_record(native, **scope)
