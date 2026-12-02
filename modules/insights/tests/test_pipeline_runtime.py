"""Authenticated runtime handoff from an admitted collection to immutable publication."""

import asyncio
import io
import json
import sys
import unittest
from pathlib import Path

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from test_pipeline_publication import (
    BATCH_ID,
    SOURCE_KEY,
    WINDOW,
    MemoryStorage,
    source_page,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from pipeline_runtime import pipeline_router


class AuthorityResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *arguments):
        self.close()


def completed_batch_publication_and_denied_runtime_handoff(source_keys=None, legacy=None):
    exported, _, _ = source_page()
    storage = MemoryStorage()
    token = "t" * 43
    scope = {
        "tenant_id": "example-tenant",
        "project_id": "example-project",
        "cell_id": "example-cell",
        "receipt": {"batch_id": BATCH_ID, "content_digest": "b" * 64, "items": 1},
        "source_keys": source_keys or [SOURCE_KEY, SOURCE_KEY.replace('"gitlab"', '"jenkins"')],
        "window": {name: value.replace("Z", "+00:00") for name, value in WINDOW.items()},
    }
    state = {"authorized": True, "reads": 0}
    scope["source_bindings"] = {
        key: {"id": "example-binding" if key == SOURCE_KEY else f"example-binding-{index}", "generation": 2, "revision": 1}
        for index, key in enumerate(scope["source_keys"])
    }
    if legacy is not None:
        from insights.pipelines import publisher
        data, manifest = publisher.project_batch(
            [exported], tenant_id=scope["tenant_id"], project_id=scope["project_id"], cell_id=scope["cell_id"],
            generation=2, window=scope["window"], observed_at=scope["window"]["end"], source_keys=scope["source_keys"],
        )
        legacy_version = publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        if legacy == "pending":
            def interrupt(key):
                if key.endswith("published.json"):
                    raise RuntimeError("interrupted legacy publication")
            storage.before_put = interrupt
            try:
                publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
            except RuntimeError:
                pass
            storage.before_put = None
            assert json.loads(storage.objects["example-bucket", "pipelines/v1/example-tenant/example-project/pending.json"])["state"] == "pending"
            assert ("example-bucket", "pipelines/v1/example-tenant/example-project/published.json") not in storage.objects
        else:
            publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        storage.writes = 0

    def gateway(request, timeout):
        state["reads"] += 1
        if (
            not state["authorized"]
            or request.get_header("Authorization") != "Bearer " + token
        ):
            raise ValueError("current export grant required")
        return AuthorityResponse(json.dumps(scope).encode())

    app = FastAPI()
    app.include_router(
        pipeline_router("https://gateway.example", storage, "example-bucket", gateway)
    )

    async def exercise():
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://worker"
        ) as client:
            endpoint = "/internal/v1/pipelines/publish?tenant_id=example-tenant&job_id=admitted-job"
            body = {"generation": 2, "pages": [exported]}
            denied = await client.post(endpoint, json=body)
            assert denied.status_code == 401 and storage.writes == 0
            denied = await client.post(
                endpoint, json=body, headers={"Authorization": "Bearer " + "x" * 43}
            )
            assert denied.status_code == 403 and storage.writes == 0
            state["authorized"] = False
            denied = await client.post(
                endpoint, json=body, headers={"Authorization": "Bearer " + token}
            )
            assert denied.status_code == 403 and storage.writes == 0
            state["authorized"] = True
            wrong = await client.post(
                endpoint,
                json={"generation": 3, "pages": [exported]},
                headers={"Authorization": "Bearer " + token},
            )
            assert wrong.status_code == 422 and storage.writes == 0, (wrong.status_code, wrong.text)
            trailing = await client.post(
                endpoint,
                json={"generation": 2, "pages": [exported, exported]},
                headers={"Authorization": "Bearer " + token},
            )
            assert trailing.status_code == 422 and storage.writes == 0
            published = await client.post(
                endpoint, json=body, headers={"Authorization": "Bearer " + token}
            )
            assert published.status_code == 200, published.text
            pointer = json.loads(
                storage.objects[
                    "example-bucket",
                    "pipelines/v1/example-tenant/example-project/published.json",
                ]
            )
            assert pointer["dataset_version"] == published.json()["dataset_version"]
            assert pointer["generation"] == 2 and state["reads"] >= 3
            from insights.pipelines.reader import PipelineReader
            history = PipelineReader(storage, "example-bucket", "example-secret").read(
                tenant_id=scope["tenant_id"], project_id=scope["project_id"], product_id="example-product",
                viewer_id="example-viewer", sources=scope["source_keys"], start=WINDOW["start"], end=WINDOW["end"],
                authorized=lambda: True,
            )
            if legacy is None:
                assert history["coverage"]["source_bindings"] == scope["source_bindings"]
                assert history["coverage"]["input_receipts"] == [{"content_digest": "b" * 64, "batch_id": BATCH_ID}]
            else:
                assert published.json()["dataset_version"] == legacy_version
                assert "source_bindings" not in history["coverage"]
            assert history["coverage"]["status"] == "complete"
            previous_pointer = storage.objects["example-bucket", "pipelines/v1/example-tenant/example-project/published.json"]
            scope["source_bindings"][SOURCE_KEY]["revision"] = 9
            mismatched = await client.post(endpoint, json=body, headers={"Authorization": "Bearer " + token})
            assert mismatched.status_code == 422
            assert storage.objects["example-bucket", "pipelines/v1/example-tenant/example-project/published.json"] == previous_pointer
            scope["source_bindings"][SOURCE_KEY]["revision"] = 1
            repeated = await client.post(
                endpoint, json=body, headers={"Authorization": "Bearer " + token}
            )
            assert repeated.status_code == 200 and repeated.json() == published.json()

    asyncio.run(exercise())


def new_authorized_snapshot_supersedes_expired_pending_receipt(test, interruption):
    storage = MemoryStorage()
    prefix = "pipelines/v1/example-tenant/example-project/"
    state = {"generation": 1, "authorized": True}
    scope = {
        "tenant_id": "example-tenant", "project_id": "example-project",
        "cell_id": "example-cell", "window": WINDOW,
        "receipt": {"batch_id": BATCH_ID, "content_digest": "b" * 64, "items": 1},
        "source_keys": [SOURCE_KEY, SOURCE_KEY.replace('"gitlab"', '"jenkins"')],
    }
    scope["source_bindings"] = {
        key: {"id": "example-binding" if key == SOURCE_KEY else f"example-binding-{index}", "generation": 2, "revision": 1}
        for index, key in enumerate(scope["source_keys"])
    }

    def gateway(request, timeout):
        if not state["authorized"] or request.get_header("Authorization") != "Bearer " + str(state["generation"]) * 43:
            raise ValueError("expired or revoked original continuation")
        return AuthorityResponse(json.dumps(scope).encode())

    def interrupt(key):
        if interruption == "revoked_before_pointer":
            if key == prefix + "pending.json":
                state["authorized"] = False
            return
        if key == prefix + "published.json":
            raise RuntimeError("process interrupted")

    app = FastAPI()
    app.include_router(pipeline_router("https://gateway.example", storage, "example-bucket", gateway))

    async def exercise():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://worker") as client:
            endpoint = "/internal/v1/pipelines/publish?tenant_id=example-tenant&job_id=admitted-job"

            async def publish(generation):
                exported, _, _ = source_page(generation=generation)
                return await client.post(endpoint, json={"generation": generation, "pages": [exported]},
                                         headers={"Authorization": "Bearer " + str(generation) * 43})

            assert (await publish(1)).status_code == 200
            state["generation"] = 2
            setattr(storage, "after_put" if interruption == "after_pointer" else "before_put", interrupt)
            if interruption == "revoked_before_pointer":
                assert (await publish(2)).status_code == 403
            else:
                with test.assertRaisesRegex(RuntimeError, "process interrupted"):
                    await publish(2)
            storage.before_put = storage.after_put = None
            visible = json.loads(storage.objects["example-bucket", prefix + "published.json"])
            assert visible["generation"] == (2 if interruption == "after_pointer" else 1)
            writes = storage.writes
            state["authorized"] = False
            assert (await publish(2)).status_code == 403
            assert storage.writes == writes
            state.update(generation=3, authorized=True)
            assert (await publish(2)).status_code == 403
            latest = await publish(3)
            assert latest.status_code == 200, latest.text
            pointer = json.loads(storage.objects["example-bucket", prefix + "published.json"])
            assert pointer["generation"] == 3
            assert pointer["dataset_version"] == latest.json()["dataset_version"]
            pending = json.loads(storage.objects["example-bucket", prefix + "pending.json"])
            assert pending["state"] == "completed" and pending["pointer"] == pointer

    asyncio.run(exercise())


class PipelineRuntimeTest(unittest.TestCase):
    def test_single_and_same_provider_source_publication(self):
        for selection in ([SOURCE_KEY], [SOURCE_KEY, SOURCE_KEY.replace('"example-scope"', '"second-scope"')]):
            with self.subTest(selection=selection):
                completed_batch_publication_and_denied_runtime_handoff(selection)

    def test_completed_batch_publication_and_denied_runtime_handoff(self):
        completed_batch_publication_and_denied_runtime_handoff()

    def test_resume_legacy_paired_publication_without_changing_its_identity(self):
        for legacy in ("pending", "published"):
            with self.subTest(legacy=legacy):
                completed_batch_publication_and_denied_runtime_handoff(legacy=legacy)

    def test_new_authorized_snapshot_supersedes_expired_pending_receipt(self):
        for interruption in ("before_pointer", "after_pointer", "revoked_before_pointer"):
            with self.subTest(interruption=interruption):
                new_authorized_snapshot_supersedes_expired_pending_receipt(self, interruption)
