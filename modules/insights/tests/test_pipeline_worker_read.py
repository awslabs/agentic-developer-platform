"""Exercise the real worker route, isolated authorization and sealed pipeline data."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
import multiprocessing
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "emitter"))
import pipeline_runtime
from test_pipeline_publication import SOURCE_KEY, WINDOW
import test_pipeline_reader


class AuthorityOpener:
    def __init__(self, log_path, *, delay_at=0, delay=0, revoke=False):
        self.log_path = log_path
        self.delay_at = delay_at
        self.delay = delay
        self.revoke = revoke
        self.calls = 0

    def __call__(self, request, timeout):
        self.calls += 1
        with open(self.log_path, "a") as log:
            log.write(json.dumps({"call": self.calls, "pid": os.getpid(), "timeout": timeout, "url": request.full_url}) + "\n")
        if self.calls >= self.delay_at:
            time.sleep(self.delay)
        if request.full_url.endswith("/auth/me"):
            body = {"org_id": "example-tenant", "user_id": "example-viewer"}
        elif request.full_url.endswith("/bindings"):
            body = {"items": [] if self.revoke and self.calls > 5 else [{
                "status": "healthy", "selection": {"connection_ref": {"id": "example-gitlab"}, "native_id": "example-scope"}
            }]}
        else:
            body = {"tenant_id": "example-tenant", "project_id": "example-project"}
        return io.BytesIO(json.dumps(body).encode())


class WorkerReadTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.log_path = str(Path(self.directory.name) / "authority.jsonl")
        fixture = test_pipeline_reader.PipelineReaderTest()
        fixture.setUp()
        self.storage = fixture.storage
        environment = patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "example-test-key"})
        environment.start()
        self.addCleanup(environment.stop)
        self.params = {
            "tenant_id": "example-tenant", "project_id": "example-project", "product_id": "example-product",
            "start": WINDOW["start"], "end": WINDOW["end"], "source": [SOURCE_KEY, test_pipeline_reader.JENKINS_KEY], "limit": 2,
        }

    async def request(self, opener, **router_options):
        app = FastAPI()
        publication_gateway = router_options.pop("publication_gateway", "https://gateway.example")
        app.include_router(pipeline_runtime.pipeline_router(publication_gateway, self.storage, "example-bucket", opener=opener, **router_options))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker.test") as client:
            return await client.get("/internal/v1/pipelines/read", params=self.params, headers={"Authorization": "Bearer example-token"})

    async def assert_worker_stopped(self, process_id):
        for attempt in range(100):
            if process_id not in [process.pid for process in multiprocessing.active_children()]:
                break
            await asyncio.sleep(0.02)
        with self.assertRaises(ProcessLookupError):
            os.kill(process_id, 0)

    async def test_internal_publication_origin_does_not_replace_https_reader_authority(self):
        response = await self.request(
            AuthorityOpener(self.log_path),
            publication_gateway="http://bedrockgateway.adp-gateway.svc.cluster.local",
            read_gateway_url="https://gateway.example",
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["native_id"] for item in response.json()["items"]], ["7", "8"])
        calls = [json.loads(line) for line in Path(self.log_path).read_text().splitlines()]
        self.assertTrue(calls)
        self.assertTrue(all(call["url"].startswith("https://gateway.example/") for call in calls))

    def test_worker_rejects_invalid_named_limit_at_startup(self):
        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_QUERY_TIMEOUT_SECONDS": "31"}):
            with self.assertRaisesRegex(ValueError, "INSIGHTS_PIPELINE_QUERY_TIMEOUT_SECONDS"):
                pipeline_runtime.pipeline_router("https://gateway.example", None, "example-bucket")

    async def test_gateway_authenticated_reader_returns_real_published_rows(self):
        before = self.storage.writes
        response = await self.request(AuthorityOpener(self.log_path))
        revoked = await self.request(AuthorityOpener(self.log_path, revoke=True))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["native_id"] for item in response.json()["items"]], ["7", "8"])
        self.assertIsNotNone(response.json()["next_cursor"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(revoked.status_code, 404, revoked.text)
        self.assertNotIn("native_id", revoked.text)
        self.assertEqual(self.storage.writes, before)

    async def test_ongoing_feed_keys_are_validated_and_read_from_published_bytes(self):
        from insights.pipelines import publisher
        from test_pipeline_publication import MemoryStorage, source_page
        source = publisher._source_key({**json.loads(SOURCE_KEY), "FeedMode": "pipeline.runs.v1", "BindingGeneration": 2})
        page = source_page()[0]
        binding = page["page"]["items"][0]["observation"]["binding"]
        self.assertEqual(binding["generation"], 2)
        self.storage = MemoryStorage()
        data, manifest = publisher.project_batch(
            [page], tenant_id="example-tenant", project_id="example-project", cell_id="example-cell",
            generation=2, window=WINDOW, observed_at=WINDOW["end"], source_keys=[source],
            source_bindings={source: binding},
        )
        publisher.store_projected_batch(self.storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        publisher.publish_version(self.storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        self.params["source"] = [source]
        response = await self.request(AuthorityOpener(self.log_path))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([item["native_id"] for item in response.json()["items"]], ["7"])
        for change in ({"BindingGeneration": True}, {"BindingGeneration": 0}, {"FeedMode": "repository.deployments.v1"}):
            self.params["source"] = [publisher._source_key({**json.loads(source), **change})]
            denied = await self.request(AuthorityOpener(self.log_path))
            self.assertEqual(denied.status_code, 404, denied.text)

    async def test_deadline_includes_authentication_initial_and_release_authority(self):
        for delay_at in (1, 2, 6):
            with self.subTest(delay_at=delay_at), patch.dict(os.environ, {"INSIGHTS_PIPELINE_QUERY_TIMEOUT_SECONDS": "2"}):
                Path(self.log_path).write_text("")
                started = time.monotonic()
                response = await self.request(AuthorityOpener(self.log_path, delay_at=delay_at, delay=10))
                elapsed = time.monotonic() - started
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.json()["detail"], "reader_deadline")
                self.assertLess(elapsed, 3)
                calls = [json.loads(line) for line in Path(self.log_path).read_text().splitlines()]
                self.assertEqual(calls[-1]["call"], delay_at)
                self.assertTrue(all(0 < call["timeout"] <= 2 for call in calls))
                self.assertTrue(all(call["pid"] != os.getpid() for call in calls))
                await self.assert_worker_stopped(calls[-1]["pid"])

    async def test_authorization_calls_share_one_budget(self):
        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_QUERY_TIMEOUT_SECONDS": "2"}):
            response = await self.request(AuthorityOpener(self.log_path, delay_at=2, delay=0.4))
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json()["detail"], "reader_deadline")
        calls = [json.loads(line) for line in Path(self.log_path).read_text().splitlines()]
        self.assertLess(len(calls), 9)
        self.assertLess(calls[-1]["timeout"], calls[0]["timeout"])

    async def test_request_cancellation_kills_authority_without_blocking_event_loop(self):
        task = asyncio.create_task(self.request(AuthorityOpener(self.log_path, delay_at=1, delay=10)))
        try:
            for attempt in range(200):
                if Path(self.log_path).exists():
                    break
                await asyncio.sleep(0.02)
            self.assertFalse(task.done())
            call = json.loads(Path(self.log_path).read_text().splitlines()[0])
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await self.assert_worker_stopped(call["pid"])
        finally:
            task.cancel()

    async def test_deadline_bounds_supervisor_admission(self):
        release = threading.Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            loop = asyncio.get_running_loop()
            loop.set_default_executor(executor)
            occupied = loop.run_in_executor(None, release.wait)
            try:
                with patch.dict(os.environ, {"INSIGHTS_PIPELINE_QUERY_TIMEOUT_SECONDS": "1"}):
                    response = await asyncio.wait_for(self.request(AuthorityOpener(self.log_path)), timeout=3)
                self.assertEqual(response.status_code, 503, response.text)
                self.assertEqual(response.json()["detail"], "reader_deadline")
                self.assertFalse(Path(self.log_path).exists())
            finally:
                release.set()
                await occupied


if __name__ == "__main__":
    unittest.main()
