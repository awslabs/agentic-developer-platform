"""ASGI and process-shared conditional-object regression for the native registry."""

import asyncio
import fcntl
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from botocore.exceptions import ClientError
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "emitter"))
import registry_runtime as runtime
from s3_admission import S3Admission
from test_i21_registry import PRODUCT, PROJECT, TENANT, ProfileFixture


class SharedS3:
    def __init__(self, directory):
        self.directory = Path(directory)

    def _file(self, key):
        return self.directory / key

    @staticmethod
    def _error(code):
        return ClientError({"Error": {"Code": code}}, "S3")

    def put_object(self, *, Key, Body, IfNoneMatch=None, IfMatch=None, **kwargs):
        filename = self._file(Key)
        filename.parent.mkdir(parents=True, exist_ok=True)
        with open(str(filename) + ".lock", "a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = filename.read_bytes() if filename.exists() else None
            if (IfNoneMatch == "*" and current is not None or
                    IfMatch is not None and (current is None or self._etag(current) != IfMatch)):
                raise self._error("PreconditionFailed")
            temporary = filename.with_name(filename.name + "." + str(os.getpid()) + ".tmp")
            temporary.write_bytes(Body)
            os.replace(temporary, filename)
        return {"ETag": self._etag(Body)}

    @staticmethod
    def _etag(value):
        return '"' + hashlib.md5(value).hexdigest() + '"'

    def get_object(self, *, Key, **kwargs):
        try:
            raw = self._file(Key).read_bytes()
        except FileNotFoundError:
            raise self._error("NoSuchKey") from None
        return {"Body": io.BytesIO(raw), "ETag": self._etag(raw)}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Prefix, **kwargs):
        yield {"Contents": [{"Key": str(path.relative_to(self.directory))}
                            for path in self.directory.rglob("*.json")
                            if str(path.relative_to(self.directory)).startswith(Prefix)]}


def process_admit(directory, fact):
    return S3Admission(SharedS3(directory), "example-bucket", "example-key").admit(
        fact["normalized_revision"], fact)


def process_ingest(directory, paged=False):
    gateway = GatewayFixture()
    if paged:
        gateway.profile.list_changes = lambda *args: {"items": [gateway.profile.change],
                                                       "next_cursor": "page-2"}
    authority = runtime.GatewayAuthority("https://gateway.example", opener=gateway.open)
    app = FastAPI()
    app.include_router(runtime.registry_router(
        authority, S3Admission(SharedS3(directory), "example-bucket", "example-key"),
        profile_url="https://gateway.example", catalog_url="https://gateway.example/v1/catalog"))

    async def call():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.post(
                f"/engineering-insights/v1/projects/{PROJECT}/registry/products/{PRODUCT}/ingest",
                headers={"Authorization": "Bearer accepted"}, json={})

    response = asyncio.run(call())
    return response.status_code, response.json()


class GatewayFixture:
    def __init__(self):
        self.profile = ProfileFixture()
        self.granted = True
        self.is_admin = True
        self.expired = False
        self.missing_revision = False
        self.catalog_granted = True
        self.catalog_status = None
        self.expire_after_catalog_read = None
        self.bindings = []
        self.catalog_reads = 0
        self.revoke_after_catalog_read = False
        self.catalog_ref = {"tenant_id": TENANT, "project_id": PROJECT,
                            "source_connection_id": "adp.catalog", "record_type": "portfolio",
                            "record_id": "example-portfolio", "record_revision": "1"}
        self.catalog_source_revisions = [self.catalog_ref]
        self.calls = []
        self.native_allowed = False

    def open(self, request, timeout=30):
        path = urlsplit(request.full_url).path
        self.calls.append(path)
        if request.get_header("Authorization") != "Bearer accepted" or not self.granted:
            raise HTTPError(request.full_url, 403, "denied", {}, None)
        if path == "/auth/me":
            result = {"org_id": TENANT, "user_id": "example-publisher", "is_admin": self.is_admin}
        elif path == f"/v1/products/{PRODUCT}/projects/{PROJECT}":
            result = {"tenant_id": TENANT, "project_id": PROJECT}
        elif path == f"/v1/products/{PRODUCT}/projects/{PROJECT}/changes":
            cursor = parse_qs(urlsplit(request.full_url).query).get("cursor", [None])[0]
            result = self.profile.list_changes(PRODUCT, PROJECT, cursor)
        elif path in (f"/v1/products/{PRODUCT}/projects/{PROJECT}/revisions/1",
                      f"/v1/products/{PRODUCT}/projects/{PROJECT}/revisions/2"):
            if self.expired:
                raise HTTPError(request.full_url, 410, "expired", {}, None)
            if self.missing_revision:
                raise HTTPError(request.full_url, 404, "missing", {}, None)
            result = self.profile.get_revision(PRODUCT, PROJECT, int(path.rsplit("/", 1)[-1]))
        elif path == f"/v1/products/{PRODUCT}/projects/{PROJECT}/bindings":
            result = {"items": self.bindings, "next_cursor": None}
        elif path == f"/engineering-insights/v2/projects/{PROJECT}/native-lineage-authority":
            query = parse_qs(urlsplit(request.full_url).query)
            if not self.native_allowed or query not in (
                {"product_id": [PRODUCT], "source": ["adp.delivery"]},
                {"product_id": [PRODUCT], "source": ["adp.usage"]},
            ):
                raise HTTPError(request.full_url, 403, "denied", {}, None)
            result = {"authorized": True}
        elif path == "/v1/catalog/changes/catalog-event/revision":
            if not self.catalog_granted:
                raise HTTPError(request.full_url, 403, "denied", {}, None)
            if self.catalog_status is not None:
                raise HTTPError(request.full_url, self.catalog_status, "missing", {}, None)
            result = {"subject_ref": self.catalog_ref,
                      "source_ref": {**self.catalog_ref, "record_type": "change", "record_id": "catalog-event"},
                      "source_revisions": self.catalog_source_revisions, "source_event_id": "catalog-event",
                      "source_event_time": "2026-10-19T12:00:00Z",
                      "effective_at": "2026-10-18T12:00:00Z", "recorded_at": "2026-10-19T12:00:00Z",
                      "mapping_version": "catalog-1", "record_type": "context_record",
                      "source_snapshot": {"name": "Example"}}
            self.catalog_reads += 1
            if self.catalog_reads == self.expire_after_catalog_read:
                self.catalog_status = 410
            if self.revoke_after_catalog_read:
                self.catalog_granted = False
        else:
            raise HTTPError(request.full_url, 404, "not found", {}, None)
        return io.BytesIO(json.dumps(result).encode())


class RegistryRuntimeTests(unittest.TestCase):
    def test_scoped_repository_grant_is_concurrent_and_rechecks_revocation(self):
        from threading import Barrier
        gateway = GatewayFixture()
        gateway.bindings = [{"status": "healthy", "selection": {
            "connection_ref": {"id": "repo-a"}, "native_id": "42"}}]
        barrier = Barrier(2, timeout=2)

        def together(request, timeout=30):
            barrier.wait()
            return gateway.open(request, timeout)

        authority = runtime.GatewayAuthority("https://gateway.example", opener=together)
        actor = {"org_id": TENANT, "user_id": "example-publisher"}
        reference = {"record_type": "repository", "record_id": "42"}
        self.assertTrue(authority.grant("accepted", actor, TENANT, PROJECT, PRODUCT, "repo-a", reference))
        self.assertFalse(authority.grant("accepted", actor, TENANT, PROJECT, PRODUCT, "repo-a",
                                         reference | {"record_id": "43"}))
        gateway.granted = False
        self.assertFalse(authority.grant("accepted", actor, TENANT, PROJECT, PRODUCT, "repo-a", reference))

    def test_mixed_native_and_repository_grants_are_fresh_and_concurrent(self):
        from threading import Barrier
        gateway = GatewayFixture()
        gateway.native_allowed = True
        gateway.bindings = [{"status": "healthy", "selection": {"connection_ref": {"id": source}}}
                            for source in ("repo-a", "repo-b")]
        barrier = Barrier(2, timeout=2)

        def together(request, timeout=30):
            if urlsplit(request.full_url).path.endswith(("/bindings", "/native-lineage-authority")):
                barrier.wait()
            return gateway.open(request, timeout)

        authority = runtime.GatewayAuthority("https://gateway.example", opener=together)
        actor = {"org_id": TENANT, "user_id": "example-publisher"}
        sources = ["adp.delivery", "repo-a", "repo-b"]
        self.assertTrue(authority.grants("accepted", actor, TENANT, PROJECT, PRODUCT, sources))
        self.assertEqual(sum(path.endswith("/bindings") for path in gateway.calls), 1)
        authority.opener = gateway.open
        gateway.native_allowed = False
        self.assertFalse(authority.grants("accepted", actor, TENANT, PROJECT, PRODUCT, sources))
        gateway.native_allowed = True
        gateway.bindings.pop()
        self.assertFalse(authority.grants("accepted", actor, TENANT, PROJECT, PRODUCT, sources))

    def test_native_lineage_requires_current_product_delegation(self):
        gateway = GatewayFixture()
        authority = runtime.GatewayAuthority("https://gateway.example", opener=gateway.open)
        actor = {"org_id": TENANT, "user_id": "example-publisher"}
        self.assertFalse(authority.grant("accepted", actor, TENANT, PROJECT, PRODUCT, "adp.delivery"))
        gateway.native_allowed = True
        self.assertTrue(authority.grant("accepted", actor, TENANT, PROJECT, PRODUCT, "adp.delivery"))
        self.assertTrue(authority.grant("accepted", actor, TENANT, PROJECT, PRODUCT, "adp.usage"))
        self.assertFalse(authority.grant("accepted", actor, TENANT, PROJECT, "foreign-product", "adp.delivery"))
        gateway.native_allowed = False
        self.assertFalse(authority.grant("accepted", actor, TENANT, PROJECT, PRODUCT, "adp.delivery"))

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.gateway = GatewayFixture()
        self.sink = S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key")
        self.mount()

    def mount(self):
        authority = runtime.GatewayAuthority("https://gateway.example", opener=self.gateway.open)
        self.app = FastAPI()
        self.app.include_router(runtime.registry_router(
            authority, self.sink, profile_url="https://gateway.example",
            catalog_url="https://gateway.example/v1/catalog"))

    def request(self, method, route, *, token="accepted", body=None):
        async def call():
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as client:
                return await client.request(method, route, headers={"Authorization": "Bearer " + token}
                                            if token else {}, json=body)
        return asyncio.run(call())

    @property
    def base(self):
        return f"/engineering-insights/v1/projects/{PROJECT}/registry/products/{PRODUCT}"

    def test_authenticated_profile_schema_and_persisted_readback(self):
        assert self.request("POST", self.base + "/ingest", body={}).status_code == 200
        self.mount()
        response = self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["facts"]), 3)
        revision = response.json()["facts"][0]
        path = self.base + f"/facts/adp.profile/profile-registry-1/{revision}"
        stored = self.request("GET", path)
        self.assertEqual(stored.status_code, 200)
        self.assertEqual(list(runtime.VALIDATOR.iter_errors(stored.json())), [])
        self.assertEqual(stored.json()["source_event_id"], self.gateway.profile.change["event_id"])
        self.assertEqual(stored.json()["subject_ref"], self.gateway.profile.product_ref)
        self.assertEqual(stored.json()["source_revisions"], [self.gateway.profile.product_ref])
        self.assertEqual(stored.json()["recorded_at"], self.gateway.profile.change["recorded_at"])
        self.assertEqual(self.sink.read_fact(TENANT, PROJECT, "adp.profile", "profile-registry-1", revision), stored.json())

    def test_concurrent_replay_conflict_and_checkpoint(self):
        fact = self.gateway.profile.change
        sample = {"tenant_id": TENANT, "project_id": PROJECT, "source_connection_id": "adp.profile",
                  "schema_version": "registry/1.0", "mapping_version": "profile-registry-1",
                  "normalized_revision": "example-revision", "payload": fact}
        with ProcessPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(process_admit, [self.directory.name] * 2, [sample] * 2))
        self.assertEqual(sum(result is None for result in results), 1)
        self.assertEqual(sum(result == sample for result in results), 1)
        conflicting = {**sample, "payload": {"forged": True}}
        self.assertEqual(process_admit(self.directory.name, conflicting), sample)
        self.sink.quarantine({"tenant_id": TENANT, "project_id": PROJECT,
                              "source_event_id": "example-event", "reason": "conflicting_immutable_revision"})
        self.assertEqual(len(self.sink.list_quarantine(TENANT, PROJECT)), 1)
        self.assertTrue(self.sink.advance(TENANT, PROJECT, "adp.profile", PRODUCT, "page-2", None))
        checkpoint, etag = self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT)
        self.assertEqual(checkpoint, {"cursor": "page-2"})
        self.assertFalse(self.sink.advance(TENANT, PROJECT, "adp.profile", PRODUCT, "stale", None))
        self.assertTrue(self.sink.advance(TENANT, PROJECT, "adp.profile", PRODUCT, "page-3", etag))

    def test_fact_is_invisible_until_manifest_commit_after_restart(self):
        fact = {"tenant_id": TENANT, "project_id": PROJECT, "source_connection_id": "adp.profile",
                "schema_version": "registry/1.0", "mapping_version": "profile-registry-1",
                "normalized_revision": "uncommitted", "source_snapshot": {"secret": "pending"}}
        self.sink.admit("uncommitted", fact)
        restarted = S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key")
        self.assertIsNone(restarted.read_fact(TENANT, PROJECT, "adp.profile", "profile-registry-1", "uncommitted"))
        restarted.commit_batch(TENANT, PROJECT, "adp.profile", "batch-1", [fact])
        self.assertEqual(restarted.read_fact(TENANT, PROJECT, "adp.profile", "profile-registry-1", "uncommitted"), fact)
        restarted.commit_batch(TENANT, PROJECT, "adp.profile", "batch-1", [fact])
        different = {**fact, "normalized_revision": "different"}
        restarted.admit("different", different)
        with self.assertRaisesRegex(ValueError, "conflicting batch"):
            restarted.commit_batch(TENANT, PROJECT, "adp.profile", "batch-1", [different])
        self.assertIsNone(restarted.read_fact(TENANT, PROJECT, "adp.profile", "profile-registry-1", "different"))
        self.assertEqual(restarted.list_quarantine(TENANT, PROJECT)[0]["reason"], "conflicting_batch_manifest")

    def test_missing_fact_cannot_commit_manifest_or_advance_checkpoint(self):
        absent = {"tenant_id": TENANT, "project_id": PROJECT, "source_connection_id": "adp.profile",
                  "schema_version": "registry/1.0", "mapping_version": "profile-registry-1",
                  "normalized_revision": "missing"}
        with self.assertRaisesRegex(ValueError, "not committed"):
            self.sink.commit_batch(TENANT, PROJECT, "adp.profile", "batch-missing", [absent])
        self.assertIsNone(self.sink.read_fact(TENANT, PROJECT, "adp.profile", "profile-registry-1", "missing"))
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT), (None, None))

    def test_two_process_asgi_replay_and_conflicting_revision(self):
        with ProcessPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(process_ingest, [self.directory.name] * 2))
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(results[0][1]["facts"], results[1][1]["facts"])
        revision = results[0][1]["facts"][0]
        original = self.sink.read_fact(TENANT, PROJECT, "adp.profile", "profile-registry-1", revision)
        self.gateway.profile.revision["product"]["name"] = "Changed without revision"
        self.assertEqual(self.request("POST", self.base + "/ingest", body={}).status_code, 422)
        self.assertEqual(self.sink.read_fact(TENANT, PROJECT, "adp.profile", "profile-registry-1", revision), original)
        self.assertEqual(self.sink.list_quarantine(TENANT, PROJECT)[0]["reason"], "conflicting_immutable_revision")

    def test_out_of_order_source_delivery_and_shared_cursor_race(self):
        second = {**self.gateway.profile.change, "revision": 2,
                  "event_id": "example-change-2", "relationship_versions": []}
        self.gateway.profile.list_changes = lambda *args: {
            "items": [second, self.gateway.profile.change], "next_cursor": "page-2"}
        self.gateway.profile.get_revision = lambda product, project, revision: {
            **ProfileFixture().revision, "revision": revision}
        outcome = self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(outcome.status_code, 200, outcome.text)
        revisions = outcome.json()["facts"]
        events = [self.sink.read_fact(TENANT, PROJECT, "adp.profile", "profile-registry-1", revision)["source_event_id"]
                  for revision in revisions]
        self.assertEqual(events, ["example-change-1"] * 3 + ["example-change-2"] * 2)
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT)[0], {"cursor": "page-2"})
        self.assertEqual(self.request("POST", self.base + "/ingest", body={"cursor": "stale"}).status_code, 409)

    def test_two_process_asgi_cursor_race_is_idempotent(self):
        with ProcessPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(process_ingest, [self.directory.name] * 2, [True] * 2))
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(results[0][1]["facts"], results[1][1]["facts"])
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT)[0], {"cursor": "page-2"})

    def test_crash_after_fact_before_checkpoint_replays_original(self):
        self.gateway.profile.list_changes = lambda *args: {
            "items": [self.gateway.profile.change], "next_cursor": "page-2"}
        self.sink.advance = lambda *args: (_ for _ in ()).throw(RuntimeError("simulated crash"))
        with self.assertRaisesRegex(RuntimeError, "simulated crash"):
            self.request("POST", self.base + "/ingest", body={})
        self.sink = S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key")
        self.mount()
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT), (None, None))
        revision = self.request("POST", self.base + "/ingest", body={}).json()["facts"][0]
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT)[0], {"cursor": "page-2"})
        self.assertEqual(len(list((Path(self.directory.name) / f"registry/v1/tenant={TENANT}/project={PROJECT}/facts").rglob("*.json"))), 3)
        self.assertEqual(self.sink.read_fact(TENANT, PROJECT, "adp.profile", "profile-registry-1", revision)["normalized_revision"], revision)

    def test_cursor_recovery_requires_durable_reason_and_current_checkpoint(self):
        scope = (TENANT, PROJECT, "adp.profile", PRODUCT)
        self.assertTrue(self.sink.advance(*scope, "expired-page", None))
        checkpoint = self.sink.checkpoint(*scope)

        def expired_page(*args):
            raise HTTPError("https://gateway.example", 410, "revision_expired", {}, None)

        self.gateway.profile.list_changes = expired_page
        quarantine = self.sink.quarantine
        self.sink.quarantine = lambda *args: (_ for _ in ()).throw(RuntimeError("quarantine unavailable"))
        with self.assertRaisesRegex(RuntimeError, "quarantine unavailable"):
            self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(self.sink.checkpoint(*scope), checkpoint)
        self.sink.quarantine = quarantine

        def concurrent_page(*args):
            self.assertTrue(self.sink.advance(*scope, "newer-page", checkpoint[1]))
            return expired_page()

        self.gateway.profile.list_changes = concurrent_page
        response = self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "cursor_conflict")
        self.assertEqual(self.sink.checkpoint(*scope)[0], {"cursor": "newer-page"})
        self.assertEqual(self.sink.list_quarantine(TENANT, PROJECT)[0]["reason"], "page_cursor_expired")

    def test_terminal_page_cannot_clear_concurrently_advanced_checkpoint(self):
        original = self.sink.commit_batch

        def advance_before_terminal_commit(*args):
            original(*args)
            self.assertTrue(self.sink.advance(TENANT, PROJECT, "adp.profile", PRODUCT, "newer-page", None))

        self.sink.commit_batch = advance_before_terminal_commit
        response = self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["detail"], "cursor_conflict")
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT)[0], {"cursor": "newer-page"})

    def test_original_catalog_provenance_and_revocation_before_read(self):
        result = self.request("POST", self.base + "/catalog", body={
            "reference": self.gateway.catalog_ref, "change_id": "catalog-event"})
        self.assertEqual(result.status_code, 200, result.text)
        revision = result.json()["fact"]
        path = self.base + f"/facts/adp.catalog/catalog-1/{revision}"
        self.assertEqual(self.request("GET", path).json()["source_ref"]["record_id"], "catalog-event")
        self.gateway.catalog_granted = False
        denied = self.request("GET", path)
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("Example", denied.text)
        forged = {**self.gateway.catalog_ref, "project_id": "other-project"}
        self.assertEqual(self.request("POST", self.base + "/catalog", body={
            "reference": forged, "change_id": "catalog-event"}).status_code, 403)

    def test_deny_forged_or_revoked_caller_and_readback(self):
        self.assertEqual(self.request("POST", self.base + "/ingest", token="", body={}).status_code, 401)
        self.assertEqual(self.request("POST", self.base + "/ingest", token="forged", body={}).status_code, 401)
        forged = self.base.replace(PROJECT, "other-project")
        self.assertEqual(self.request("POST", forged + "/ingest", body={}).status_code, 403)
        admitted = self.request("POST", self.base + "/ingest", body={}).json()["facts"][0]
        self.gateway.granted = False
        self.assertEqual(self.request("POST", self.base + "/ingest", body={}).status_code, 401)
        self.assertEqual(self.request("GET", self.base + f"/facts/adp.profile/profile-registry-1/{admitted}").status_code, 401)

    def test_nested_binding_grant_rechecked_for_ingest_and_persisted_read(self):
        source_ref = {"tenant_id": TENANT, "project_id": PROJECT,
                      "source_connection_id": "example-connector", "record_type": "repository",
                      "record_id": "example-repo", "record_revision": "1"}
        self.gateway.profile.change["source_revisions"] = [source_ref]
        self.gateway.bindings = [{"id": "binding-id", "status": "healthy",
                                  "selection": {"connection_ref": {"id": "example-connector"},
                                                "native_id": "example-repo"}}]
        admitted = self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(admitted.status_code, 200, admitted.text)
        revision = admitted.json()["facts"][0]
        path = self.base + f"/facts/adp.profile/profile-registry-1/{revision}"
        self.assertEqual(self.request("GET", path).status_code, 200)
        self.gateway.bindings[0]["status"] = "restricted"
        denied = self.request("GET", path)
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("Example", denied.text)
        self.assertEqual(self.request("POST", self.base + "/ingest", body={}).status_code, 403)

    def test_forged_reference_and_mid_ingest_revocation_write_nothing(self):
        self.assertEqual(self.request("POST", self.base + "/catalog", body={
            "reference": {**self.gateway.catalog_ref, "tenant_id": "other-tenant"},
            "change_id": "catalog-event"}).status_code, 403)
        self.assertEqual(self.request("POST", self.base + "/ingest", body={
            "publisher_id": "forged"}).status_code, 422)
        self.gateway.profile.change["source_revisions"] = [{
            "tenant_id": TENANT, "project_id": PROJECT, "source_connection_id": "example-connector",
            "record_type": "repository", "record_id": "other-repo", "record_revision": "1"}]
        self.gateway.bindings = [{"id": "binding-id", "status": "healthy",
                                  "selection": {"connection_ref": {"id": "example-connector"},
                                                "native_id": "example-repo"}}]
        self.assertEqual(self.request("POST", self.base + "/ingest", body={}).status_code, 403)
        self.gateway.profile.change["source_revisions"] = [self.gateway.profile.product_ref]
        original = self.gateway.profile.get_revision

        def revoke_after_read(*args):
            result = original(*args)
            self.gateway.granted = False
            return result

        self.gateway.profile.get_revision = revoke_after_read
        self.assertEqual(self.request("POST", self.base + "/ingest", body={}).status_code, 403)
        self.assertEqual(list(Path(self.directory.name).rglob("facts/**/*.json")), [])
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT), (None, None))

    def test_catalog_revocation_after_readback_does_not_store_fact(self):
        self.gateway.revoke_after_catalog_read = True
        result = self.request("POST", self.base + "/catalog", body={
            "reference": self.gateway.catalog_ref, "change_id": "catalog-event"})
        self.assertEqual(result.status_code, 403)
        self.assertEqual(self.gateway.catalog_reads, 1)
        self.assertEqual(list(Path(self.directory.name).rglob("facts/**/*.json")), [])

    def test_nested_grant_revoked_after_staging_denies_without_fact(self):
        source_ref = {"tenant_id": TENANT, "project_id": PROJECT,
                      "source_connection_id": "example-connector", "record_type": "repository",
                      "record_id": "example-repo", "record_revision": "1"}
        self.gateway.profile.change["source_revisions"] = [source_ref]
        self.gateway.bindings = [{"id": "binding-id", "status": "healthy",
                                  "selection": {"connection_ref": {"id": "example-connector"},
                                                "native_id": "example-repo"}}]
        original = self.sink.existing_fact

        def revoke_after_stage(fact):
            result = original(fact)
            self.gateway.bindings[0]["status"] = "restricted"
            return result

        self.sink.existing_fact = revoke_after_stage
        result = self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(result.status_code, 403)
        self.assertNotIn("Example", result.text)
        self.assertEqual(list(Path(self.directory.name).rglob("facts/**/*.json")), [])
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT), (None, None))

    def test_expired_snapshot_quarantine_survives_restart_without_checkpoint(self):
        self.gateway.expired = True
        self.gateway.profile.list_changes = lambda *args: {
            "items": [self.gateway.profile.change], "next_cursor": "page-2"}
        result = self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json(), {"detail": "source_quarantined"})
        self.assertEqual(list(Path(self.directory.name).rglob("facts/**/*.json")), [])
        self.sink = S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key")
        self.mount()
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT), (None, None))
        reasons = self.request("GET", self.base + "/quarantine")
        self.assertEqual(reasons.status_code, 200)
        self.assertEqual(reasons.json()["items"][0]["reason"], "snapshot_expired")
        self.assertEqual(reasons.json()["items"][0]["source_event_id"], "example-change-1")
        self.gateway.is_admin = False
        self.assertEqual(self.request("GET", self.base + "/quarantine").status_code, 403)
        self.gateway.is_admin = True
        self.assertEqual(self.request("POST", self.base + "/ingest", body={}).status_code, 409)
        self.assertEqual(len(self.sink.list_quarantine(TENANT, PROJECT)), 1)
        self.gateway.expired = False
        self.sink = S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key")
        self.mount()
        repaired = self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(repaired.status_code, 200, repaired.text)
        self.assertEqual(repaired.json()["next_cursor"], "page-2")
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT)[0], {"cursor": "page-2"})
        self.assertIsNotNone(S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key").read_fact(
            TENANT, PROJECT, "adp.profile", "profile-registry-1", repaired.json()["facts"][0]))

    def test_unresolvable_revision_stops_entire_page_before_fact_or_cursor(self):
        first = self.gateway.profile.change
        second = {**first, "event_id": "unresolvable-event", "revision": 2}
        self.gateway.profile.list_changes = lambda *args: {"items": [first, second], "next_cursor": "page-2"}
        original = self.gateway.profile.get_revision

        def missing_second(product_id, project_id, revision):
            if revision == 2:
                raise HTTPError("https://gateway.example/revisions/2", 404, "missing", {}, None)
            return original(product_id, project_id, revision)

        self.gateway.profile.get_revision = missing_second
        result = self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json(), {"detail": "source_quarantined"})
        restarted = S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key")
        self.assertEqual(restarted.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT), (None, None))
        self.assertEqual(restarted.list_quarantine(TENANT, PROJECT)[0]["reason"], "revision_unresolvable")
        self.assertEqual(list(Path(self.directory.name).rglob("facts/**/*.json")), [])

    def test_quarantine_write_failure_never_reports_success(self):
        self.gateway.expired = True
        self.sink.quarantine = lambda reason: (_ for _ in ()).throw(RuntimeError("storage failure"))
        with self.assertRaisesRegex(RuntimeError, "storage failure"):
            self.request("POST", self.base + "/ingest", body={})
        self.assertEqual(self.sink.checkpoint(TENANT, PROJECT, "adp.profile", PRODUCT), (None, None))
        self.assertEqual(list(Path(self.directory.name).rglob("facts/**/*.json")), [])

    def test_catalog_snapshot_expires_between_reads_and_replays_after_restart(self):
        self.gateway.expire_after_catalog_read = 1
        result = self.request("POST", self.base + "/catalog", body={
            "reference": self.gateway.catalog_ref, "change_id": "catalog-event"})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json(), {"detail": "source_quarantined"})
        self.assertEqual(list(Path(self.directory.name).rglob("facts/**/*.json")), [])
        self.sink = S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key")
        self.mount()
        self.assertEqual(self.request("GET", self.base + "/quarantine").json()["items"][0]["reason"],
                         "snapshot_expired")
        self.gateway.catalog_status = None
        self.gateway.expire_after_catalog_read = None
        replay = self.request("POST", self.base + "/catalog", body={
            "reference": self.gateway.catalog_ref, "change_id": "catalog-event"})
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertIsNotNone(S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key").read_fact(
            TENANT, PROJECT, "adp.catalog", "catalog-1", replay.json()["fact"]))

    def native_catalog_reference(self):
        reference = {**self.gateway.catalog_ref, "source_connection_id": "example-github",
                     "record_type": "story", "record_id": "example-work-node"}
        self.gateway.catalog_source_revisions.append(reference)
        self.gateway.bindings = [{"status": "healthy", "selection": {
            "connection_ref": {"id": "example-github"}, "native_id": "123"}}]

    def test_native_catalog_expiry_during_reference_checks_survives_restart(self):
        self.native_catalog_reference()
        for reads_before_expiry in (1, 3):
            with self.subTest(reads_before_expiry=reads_before_expiry), tempfile.TemporaryDirectory() as directory:
                self.sink = S3Admission(SharedS3(directory), "example-bucket", "example-key")
                self.mount()
                self.gateway.catalog_status = None
                self.gateway.catalog_reads = 0
                self.gateway.expire_after_catalog_read = reads_before_expiry
                body = {"reference": self.gateway.catalog_ref, "change_id": "catalog-event"}
                result = self.request("POST", self.base + "/catalog", body=body)
                self.assertEqual(result.status_code, 409, result.text)
                self.assertEqual(result.json(), {"detail": "source_quarantined"})
                self.assertEqual(self.gateway.catalog_reads, reads_before_expiry)
                self.assertEqual(list(Path(directory).rglob("facts/**/*.json")), [])
                self.assertEqual(list(Path(directory).rglob("manifests/**/*.json")), [])
                self.sink = S3Admission(SharedS3(directory), "example-bucket", "example-key")
                self.mount()
                reasons = self.request("GET", self.base + "/quarantine")
                self.assertEqual(reasons.status_code, 200)
                self.assertEqual(len(reasons.json()["items"]), 1)
                reason = reasons.json()["items"][0]
                self.assertEqual(reason["reason"], "snapshot_expired")
                self.assertEqual(reason["source_event_id"], "catalog-event")
                self.assertNotIn("source_snapshot", reason)
                self.gateway.is_admin = False
                self.assertEqual(self.request("GET", self.base + "/quarantine").status_code, 403)
                self.gateway.is_admin = True
                self.gateway.catalog_status = None
                self.gateway.expire_after_catalog_read = None
                replay = self.request("POST", self.base + "/catalog", body=body)
                self.assertEqual(replay.status_code, 200, replay.text)
                self.assertIsNotNone(self.sink.read_fact(
                    TENANT, PROJECT, "adp.catalog", "catalog-1", replay.json()["fact"]))

    def test_native_catalog_revocation_denies_without_quarantine(self):
        self.native_catalog_reference()
        self.gateway.revoke_after_catalog_read = True
        result = self.request("POST", self.base + "/catalog", body={
            "reference": self.gateway.catalog_ref, "change_id": "catalog-event"})
        self.assertEqual(result.status_code, 403)
        self.assertEqual(result.json(), {"detail": "access_denied"})
        self.assertEqual(self.sink.list_quarantine(TENANT, PROJECT), [])
        self.assertEqual(list(Path(self.directory.name).rglob("facts/**/*.json")), [])

    def test_native_catalog_expired_persisted_read_denies_payload(self):
        self.native_catalog_reference()
        admitted = self.request("POST", self.base + "/catalog", body={
            "reference": self.gateway.catalog_ref, "change_id": "catalog-event"})
        self.assertEqual(admitted.status_code, 200, admitted.text)
        self.gateway.catalog_status = 410
        self.sink = S3Admission(SharedS3(self.directory.name), "example-bucket", "example-key")
        self.mount()
        response = self.request("GET", self.base + "/facts/adp.catalog/catalog-1/" + admitted.json()["fact"])
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"detail": "access_denied"})
        self.assertIsNotNone(self.sink.read_fact(TENANT, PROJECT, "adp.catalog", "catalog-1", admitted.json()["fact"]))

    def test_native_catalog_expiry_quarantine_write_failure_never_reports_success(self):
        self.native_catalog_reference()
        self.gateway.expire_after_catalog_read = 1
        self.sink.quarantine = lambda reason: (_ for _ in ()).throw(RuntimeError("storage failure"))
        with self.assertRaisesRegex(RuntimeError, "storage failure"):
            self.request("POST", self.base + "/catalog", body={
                "reference": self.gateway.catalog_ref, "change_id": "catalog-event"})
        self.assertEqual(list(Path(self.directory.name).rglob("facts/**/*.json")), [])

    def test_server_mounts_l5_alongside_registry(self):
        import importlib.util
        from unittest.mock import patch

        sys.path.insert(0, str(ROOT.parents[1] / "libs/python/adp-common/src"))
        config = {"AWS_REGION": "us-east-1", "L5_INSIGHTS_EVIDENCE_BUCKET": "example-bucket",
                  "L5_INSIGHTS_EVIDENCE_KMS_KEY": "example-key",
                  "INSIGHTS_GATEWAY_URL": "https://gateway.example",
                  "INSIGHTS_PROFILE_URL": "https://gateway.example/v1/products",
                  "INSIGHTS_CATALOG_URL": "https://gateway.example/v1/catalog"}
        spec = importlib.util.spec_from_file_location("insights_receiver_test", ROOT / "emitter/server.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, config), patch("boto3.client", return_value=SharedS3(self.directory.name)):
            spec.loader.exec_module(module)
        paths = {route.path for route in module.app.routes if hasattr(route, "path")}
        for route in module.app.routes:
            if hasattr(route, "effective_route_contexts"):
                paths.update(context.path for context in route.effective_route_contexts())
        self.assertTrue(any(path.startswith("/internal/v1/insights/") for path in paths))
        self.assertTrue(any(path.endswith("/registry/products/{product_id}/ingest") for path in paths))


if __name__ == "__main__":
    unittest.main()
