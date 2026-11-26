"""DORA route reads real sealed test publications and rechecks repository access."""

import unittest

import test_catalog_contract as catalog_fixture
from dora_runtime import dora_router
from fastapi import FastAPI
from fastapi.testclient import TestClient
from insights.datasets import publisher, story_trace
from test_dora import SUBJECT, WINDOW, fixture


class DoraRuntimeTest(unittest.TestCase):
    def setUp(self):
        base = catalog_fixture.CatalogContractTest()
        base.setUp()
        self.sink, self.storage = base.sink, base.storage
        rows = fixture()

        def replace(value):
            if isinstance(value, dict):
                return {key: "source-a" if key == "source_connection_id" else replace(child) for key, child in value.items()}
            if isinstance(value, list):
                return [replace(child) for child in value]
            return value

        rows = replace(rows)
        admission = self.sink.admit(1, rows, revision="revision-a")
        content, manifest = story_trace.build(self.storage, self.sink.bucket, self.sink,
            tenant_id="tenant-a", project_id="project-a", product_id="product-a", admission_ids=[admission], generation=1)
        publisher.store_dataset(self.storage, self.sink.bucket, self.sink, content=content, manifest=manifest)
        self.pointer = publisher.publish(self.storage, self.sink.bucket, self.sink, manifest=manifest, authorize=lambda _: True)
        self.allowed = True
        self.calls = 0
        self.revoke_after_read = False
        outer = self

        class Authority:
            def authenticate(self, authorization):
                if authorization != "Bearer test-token":
                    from fastapi import HTTPException
                    raise HTTPException(401)
                return "test-token", {"org_id": "tenant-a", "user_id": "user-a"}

            def grant(self, token, actor, tenant, project, product, source, reference):
                outer.calls += 1
                return outer.allowed and not (outer.revoke_after_read and outer.calls > 1) and (
                    tenant, project, product, source, reference) == (
                        "tenant-a", "project-a", "product-a", "source-a", {"record_type": "repository", "record_id": "42"})

        app = FastAPI()
        app.include_router(dora_router(Authority(), self.sink, enabled=lambda: True))
        self.client = TestClient(app)
        self.params = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
            **SUBJECT, "source_connection_id": "source-a", "environment": "production",
            **{key: WINDOW[key] for key in ("start", "end")}}

    def read(self, **changes):
        return self.client.get("/internal/v2/dora", params=self.params | changes, headers={"Authorization": "Bearer test-token"})

    def test_published_evidence_reaches_metric_route(self):
        result = self.read()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["metrics"]["deployment_frequency"]["value"], 0.2)
        self.assertEqual(result.json()["dataset_version"], self.pointer["dataset_version"])
        self.assertEqual(result.headers["cache-control"], "no-store")
        self.assertEqual(self.calls, 2)

    def test_cross_project_repository_and_release_revocation_are_denied(self):
        for changes in ({"project_id": "other-project"}, {"source_scope": "43"}):
            result = self.read(**changes)
            self.assertEqual(result.status_code, 403)
            self.assertNotIn("metrics", result.text)
        self.calls = 0
        self.revoke_after_read = True
        self.assertEqual(self.read().status_code, 403)

    def test_tampered_history_is_not_used(self):
        base = publisher.prefix(self.sink, "tenant-a", "project-a", "product-a")
        key = base + f"versions/{self.pointer['dataset_version']}/history.parquet"
        self.storage.put_object(Bucket=self.sink.bucket, Key=key, Body=b"tampered", ContentType="application/octet-stream")
        result = self.read()
        self.assertEqual(result.status_code, 409, result.text)
        self.assertNotIn("metrics", result.text)


if __name__ == "__main__":
    unittest.main()
