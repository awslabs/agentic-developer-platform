"""Ensure both actual runtime images carry the code they execute."""

import importlib.util
import asyncio
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient


ROOT = Path(__file__).resolve().parents[1]


class ImageRuntimeTest(unittest.TestCase):
    def test_worker_cold_start_with_docker_copy_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            packaged = Path(directory)
            for line in (ROOT / "worker/Dockerfile").read_text().splitlines():
                fields = shlex.split(line)
                if not fields or fields[0] != "COPY":
                    continue
                destination = packaged / fields[-1].removeprefix("/app/")
                for source in fields[1:-1]:
                    original = ROOT.parents[1] / source
                    target = destination / original.name if fields[-1].endswith("/") and original.is_file() else destination
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if original.is_dir():
                        shutil.copytree(original, target, dirs_exist_ok=True)
                    else:
                        shutil.copyfile(original, target)
            environment = {**os.environ, "AWS_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "testing",
                           "AWS_SECRET_ACCESS_KEY": "testing", "AWS_EC2_METADATA_DISABLED": "true",
                           "L5_INSIGHTS_EVIDENCE_BUCKET": "example-bucket", "L5_INSIGHTS_EVIDENCE_KMS_KEY": "example-key",
                           "INSIGHTS_GATEWAY_URL": "https://gateway.example", "INSIGHTS_PROFILE_URL": "https://profile.example",
                           "INSIGHTS_CATALOG_URL": "https://catalog.example", "INSIGHTS_ADMISSION_ENABLED": "false"}
            result = subprocess.run([sys.executable, "-I", "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); import server; assert server.health() == {'status': 'ok'}",
                str(packaged)], cwd=directory, env=environment, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_restricted_contexts_include_every_docker_copy_source(self):
        spec = importlib.util.spec_from_file_location("publisher", ROOT / "scripts/publish-emitter-image.py")
        publisher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(publisher)
        for service, paths in (("emitter", publisher.EMITTER_CONTEXT_PATHS),
                               ("worker", publisher.WORKER_CONTEXT_PATHS)):
            for line in (ROOT / service / "Dockerfile").read_text().splitlines():
                fields = shlex.split(line)
                if fields and fields[0] == "COPY":
                    for source in fields[1:-1]:
                        with self.subTest(service=service, source=source):
                            self.assertTrue(any(source == entry or source.startswith(entry + "/")
                                                for entry in paths), f"Missing build context source: {source}")

    def test_dockerfiles_copy_every_insights_runtime_import(self):
        expected = {
            "emitter": ["server.py", "usage_adapter.py", "registry_adapter.py",
                        "registry_runtime.py", "s3_admission.py"],
            "worker": ["server.py", "pipeline_runtime.py", "story_runtime.py", "deployment_runtime.py", "repository_deployments.py", "dataset_runtime.py", "publication_refresh.py", "schedule_runtime.py", "source_refresh.py", "continuous_runtime.py", "registry_adapter.py", "registry_runtime.py",
                       "s3_admission.py", "upload_sessions.py", "story_history.py", "jira_snapshot.py", "source.py"],
        }
        for service, modules in expected.items():
            with self.subTest(service=service):
                dockerfile = (ROOT / service / "Dockerfile").read_text()
                for name in modules:
                    self.assertIn(name, dockerfile)
                self.assertIn("/app/registry-admission.schema.json", dockerfile)
                self.assertIn('USER appuser', dockerfile)
                self.assertIn('CMD ["uvicorn", "server:app"', dockerfile)
                if service == "worker":
                    self.assertIn("projection.py modules/insights/results.py", dockerfile)

    def test_worker_exposes_authorized_pipeline_publication_and_read(self):
        settings = {
            "AWS_REGION": "us-east-1",
            "AWS_ACCESS_KEY_ID": "testing",
            "AWS_SECRET_ACCESS_KEY": "testing",
            "AWS_EC2_METADATA_DISABLED": "true",
            "L5_INSIGHTS_EVIDENCE_BUCKET": "example-bucket",
            "L5_INSIGHTS_EVIDENCE_KMS_KEY": "example-key",
            "INSIGHTS_GATEWAY_URL": "https://gateway.example",
            "INSIGHTS_PROFILE_URL": "https://gateway.example/v1/products",
            "INSIGHTS_CATALOG_URL": "https://gateway.example/v1/catalog",
            "INSIGHTS_SOURCE_REFRESH_ENABLED": "true",
            "INSIGHTS_SERVICE_GATEWAY_URL": "https://service.example/dev",
        }
        spec = importlib.util.spec_from_file_location("worker_server", ROOT / "worker" / "server.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, settings), patch.object(sys, "path", [str(ROOT.parent), str(ROOT), str(ROOT / "worker"), str(ROOT / "emitter"), *sys.path]):
            spec.loader.exec_module(module)
        routes = {(path, tuple(sorted(method.upper() for method in methods)))
                  for path, methods in module.app.openapi()["paths"].items()}
        self.assertIn(("/engineering-insights/v1/projects/{project_id}/registry/products/{product_id}/facts/{source}/{mapping}/{revision}", ("GET",)), routes)
        self.assertIn(("/health", ("GET",)), routes)
        self.assertEqual({path for path, methods in routes if "POST" in methods},
                          {"/internal/v1/pipelines/publish", "/internal/v1/stories/publish", "/internal/v1/deployments/publish", "/internal/v1/jira-snapshots/publish", "/internal/v2/datasets/publish", "/internal/v2/datasets/refresh",
                           "/internal/v2/datasets/slots/tick", "/internal/v2/sources/slots/tick", "/internal/v2/sources/continuous/tick"})
        self.assertEqual(module.health(), {"status": "ok"})
        self.assertTrue(hasattr(module.results, "ResultsReader"))

        async def exercise():
            async with AsyncClient(transport=ASGITransport(app=module.app), base_url="http://test") as client:
                publication = await client.post("/internal/v1/pipelines/publish",
                                                params={"tenant_id": "tenant", "job_id": "job"}, json={})
                self.assertEqual(publication.status_code, 401)
                dataset = await client.post("/internal/v2/datasets/publish", json={
                    "tenant_id": "tenant", "project_id": "project", "product_id": "product",
                    "admission_ids": ["a" * 64], "generation": 1})
                self.assertEqual(dataset.status_code, 403)
                refresh = await client.post("/internal/v2/datasets/refresh", json={
                    "tenant_id": "tenant", "project_id": "project", "product_id": "product"})
                self.assertEqual(refresh.status_code, 403)
                slot = await client.post("/internal/v2/datasets/slots/tick")
                self.assertEqual(slot.status_code, 403)
                return await client.get("/engineering-insights/v1/projects/project/registry/products/product/facts/adp.profile/map/rev")

        self.assertEqual(asyncio.run(exercise()).status_code, 401)


if __name__ == "__main__":
    unittest.main()
