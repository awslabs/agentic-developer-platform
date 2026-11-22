"""Independent object, admission and pointer checks for the general catalog."""

import hashlib
import io
import json
import pathlib
import sys
import unittest
from datetime import UTC, datetime, timedelta
from urllib.error import HTTPError

import pyarrow.parquet as parquet
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "worker"))
from insights.datasets import catalog, publisher
from dataset_runtime import dataset_router
from schedule_runtime import schedule_router
from test_pipeline_publication import MemoryStorage


BUCKET = "fixture-bucket"
TENANT = "tenant-a"
PROJECT = "project-a"
PRODUCT = "product-a"


def checksum(content):
    return hashlib.sha256(content).hexdigest()


class CommittedAdmissions:
    def __init__(self, client):
        self.client = client
        self.bucket = BUCKET
        self.sessions = {}
        self.manifests = {}

    def _part(self, value):
        if not value or "/" in value or value in (".", ".."):
            raise ValueError("invalid scope")
        return value

    def _upload_prefix(self, tenant_id, project_id):
        return f"registry/v1/tenant={tenant_id}/project={project_id}/uploads/"

    def upload_session(self, tenant_id, project_id, admission_id):
        return self.sessions.get((tenant_id, project_id, admission_id))

    def upload_manifest(self, tenant_id, project_id, admission_id):
        return self.manifests.get((tenant_id, project_id, admission_id))

    def admit(self, index, records, *, revision, policy="policy-1"):
        admission_id = f"{index:064x}"
        content = b"".join(json.dumps(record, sort_keys=True).encode() + b"\n" for record in records)
        key = self._upload_prefix(TENANT, PROJECT) + f"objects/{admission_id}/0"
        self.client.put_object(Bucket=BUCKET, Key=key, Body=content,
                               ContentType="application/x-ndjson", IfNoneMatch="*")
        item = {"name": "records.jsonl", "key": key, "size": len(content),
                "sha256": checksum(content), "record_count": len(records),
                "schema_version": "admission-v2", "media_type": "application/x-ndjson"}
        receipt_digest = checksum(json.dumps([item["sha256"]], separators=(",", ":")).encode())
        manifest = {"tenant_id": TENANT, "project_id": PROJECT,
                    "receipt": {"admission_id": admission_id, "state": "admitted", "digest": receipt_digest},
                    "source_revision": revision, "policy_revision": policy, "sources": ["source-a"],
                    "record_count": len(records), "objects": [item]}
        self.sessions[TENANT, PROJECT, admission_id] = ({"tenant_id": TENANT,
            "project_id": PROJECT, "product_id": PRODUCT}, "etag")
        self.manifests[TENANT, PROJECT, admission_id] = (manifest, "etag")
        return admission_id


class FixtureAuthority:
    def __init__(self):
        self.allowed = True
        self.base_url = "https://gateway.example.test"
        self.calls = []
        self.jobs = {}

    def authenticate(self, authorization):
        if authorization != "Bearer fixture-token":
            raise PermissionError("unauthenticated")
        return "fixture-token", {"org_id": TENANT, "user_id": "fixture-user"}

    def grant(self, token, actor, tenant_id, project_id, product_id, source):
        self.calls.append((tenant_id, project_id, product_id, source))
        return self.allowed and (tenant_id, project_id, product_id, source) == (
            TENANT, PROJECT, PRODUCT, "source-a")

    def get(self, path, token):
        if "/collection-jobs/" in path:
            return {"project_id": PROJECT, "product_id": PRODUCT,
                    "state": self.jobs[path.rsplit("/", 1)[-1]]}
        return {"tenant_id": TENANT, "project_id": PROJECT, "revision": 1}


def record(record_id, revision):
    return {"tenant_id": TENANT, "project_id": PROJECT,
            "source_connection_id": "source-a", "record_id": record_id,
            "mapping_version": "example-mapping-1", "value": f"{record_id}@{revision}"}


class CatalogContractTest(unittest.TestCase):
    def setUp(self):
        self.storage = MemoryStorage()
        self.sink = CommittedAdmissions(self.storage)
        self.authority = FixtureAuthority()
        app = FastAPI()
        app.include_router(dataset_router(self.authority, self.sink, enabled=lambda: True))
        self.client = TestClient(app)

    def publish(self, admission_ids, generation):
        return self.client.post("/internal/v2/datasets/publish", json={
            "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
            "admission_ids": admission_ids, "generation": generation,
        }, headers={"Authorization": "Bearer fixture-token"})

    def read_version(self, version):
        base = publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT) + f"versions/{version}/"
        manifest_body = self.storage.get_object(Bucket=BUCKET, Key=base + "manifest.json")["Body"].read()
        data = self.storage.get_object(Bucket=BUCKET, Key=base + "evidence.parquet")["Body"].read()
        self.assertEqual(checksum(manifest_body), version)
        manifest = json.loads(manifest_body)
        self.assertEqual(checksum(data), manifest["objects"][0]["sha256"])
        rows = parquet.read_table(io.BytesIO(data)).to_pylist()
        self.assertEqual(len(rows), manifest["row_count"])
        return manifest, rows

    def test_case_01(self):
        first = self.sink.admit(1, [record("a", 1), record("b", 1)], revision="r1")
        second = self.sink.admit(2, [record("a", 2), record("c", 1)], revision="r2")
        old = self.publish([first], 1)
        self.assertEqual(old.status_code, 200, old.text)
        current = self.publish([first, second], 2)
        self.assertEqual(current.status_code, 200, current.text)
        old_manifest, old_rows = self.read_version(old.json()["dataset_version"])
        manifest, rows = self.read_version(current.json()["dataset_version"])
        self.assertEqual({row["record_id"]: json.loads(row["record_json"])["value"]
                          for row in rows}, {"a": "a@2", "b": "b@1", "c": "c@1"})
        self.assertEqual({row["record_id"]: json.loads(row["record_json"])["value"]
                          for row in old_rows}, {"a": "a@1", "b": "b@1"})
        self.assertEqual(manifest["row_count"], 3)
        self.assertEqual([(item["admission_id"], item["source_revision"], item["policy_revision"],
                           item["mapping_versions"], item["row_count"])
                          for item in manifest["inputs"]],
                         [(first, "r1", "policy-1", ["example-mapping-1"], 2),
                          (second, "r2", "policy-1", ["example-mapping-1"], 2)])
        self.assertEqual(old_manifest["generation"], 1)
        for item in manifest["inputs"]:
            for source in item["objects"]:
                body = self.storage.get_object(Bucket=BUCKET, Key=source["key"])["Body"].read()
                self.assertEqual((len(body), checksum(body), len(body.splitlines())),
                                 (source["size"], source["sha256"], source["row_count"]))
        pointer, _ = publisher.document(self.storage, BUCKET,
            publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT) + "published.json")
        self.assertEqual(pointer, current.json())
        self.assertEqual(len(self.authority.calls) > 1, True)

    def test_case_02(self):
        grants = ["grant-a", "grant-b"]
        now = [datetime(2026, 10, 1, tzinfo=UTC)]
        enabled = [False]
        submissions = {}

        def admit(request, timeout):
            self.assertEqual(request.get_method(), "POST")
            body = json.loads(request.data)
            self.assertEqual(body["grant_ids"], grants)
            self.assertEqual(body["cutoff"], now[0].isoformat())
            self.assertEqual(request.get_header("If-profile-revision"), "1")
            key = request.get_header("Idempotency-key")
            if key not in submissions:
                submissions[key] = "job-" + str(len(submissions) + 1)
                self.authority.jobs[submissions[key]] = "running"
            return io.BytesIO(json.dumps({"job_id": submissions[key]}).encode())

        app = FastAPI()
        app.include_router(schedule_router(self.authority, self.sink,
            enabled=lambda: enabled[0], clock=lambda: now[0], opener=admit,
            selection=lambda: {"tenant_id": TENANT, "project_id": PROJECT,
                               "product_id": PRODUCT, "grant_ids": grants,
                               "sources": ["source-a", "source-b"]}))
        original_grant = self.authority.grant
        self.authority.grant = lambda *args: self.authority.allowed and args[-1] in ("source-a", "source-b")
        client = TestClient(app)

        def tick():
            return client.post("/internal/v2/datasets/slots/tick",
                               headers={"Authorization": "Bearer fixture-token"})

        self.assertEqual(tick().status_code, 403)
        self.assertEqual(len(submissions), 0)
        enabled[0] = True
        started = tick()
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual(tick().json(), started.json())
        self.assertEqual(len(submissions), 1)
        grants[:] = ["replacement-a", "replacement-b"]
        self.assertEqual(tick().json(), started.json())
        self.assertEqual(len(submissions), 1)
        now[0] += timedelta(days=1)
        self.assertEqual(tick().json()["reason"], "overlap")
        self.assertEqual(len(submissions), 1)
        now[0] += timedelta(days=1)
        self.authority.allowed = False
        self.assertEqual(tick().json()["reason"], "revoked")
        self.assertEqual(len(submissions), 1)
        self.authority.grant = original_grant
        base = "datasets/v2/slots/"
        ledgers = {key: json.loads(body) for (bucket, key), body in self.storage.objects.items()
                   if bucket == BUCKET and key.startswith(base) and key.endswith(".json")}
        self.assertEqual(len(ledgers), 4)
        self.assertEqual([row["reason"] for key, row in sorted(ledgers.items())
                          if row.get("state") == "missed"], ["overlap", "revoked"])

    def test_revoked_before_first_tick_never_admits(self):
        now = datetime(2026, 10, 1, tzinfo=UTC)
        jobs = []
        from insights.datasets.scheduler import DailyScheduler

        scheduler = DailyScheduler(self.storage, BUCKET, self.sink,
            prepare_job=lambda **kwargs: kwargs,
            admit_job=lambda **kwargs: jobs.append(kwargs), job_state=lambda job_id: "running",
            authorized=lambda: False, enabled=lambda: True, clock=lambda: now)
        self.assertEqual(scheduler.tick(tenant_id=TENANT, project_id=PROJECT,
            product_id=PRODUCT, source_ids=["source-a", "source-b"],
            grant_ids=["grant-a", "grant-b"], actor_id="fixture-user")["reason"], "revoked")
        self.assertEqual(jobs, [])

    def test_revoked_native_grant_records_missed_slot(self):
        now = datetime(2026, 10, 1, tzinfo=UTC)

        def rejected(request, timeout):
            raise HTTPError(request.full_url, 404, "revoked", {}, io.BytesIO())

        app = FastAPI()
        app.include_router(schedule_router(self.authority, self.sink, enabled=lambda: True,
            clock=lambda: now,
            selection=lambda: {"tenant_id": TENANT, "project_id": PROJECT,
                               "product_id": PRODUCT, "sources": ["source-a", "source-b"],
                               "grant_ids": ["grant-a", "grant-b"]},
            opener=rejected))
        self.authority.grant = lambda *args: True
        result = TestClient(app).post("/internal/v2/datasets/slots/tick",
                                      headers={"Authorization": "Bearer fixture-token"})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["reason"], "revoked")
        ledgers = [json.loads(body) for (bucket, key), body in self.storage.objects.items()
                   if bucket == BUCKET and key.endswith("2026-10-01.json")]
        self.assertEqual(ledgers, [result.json()])

    def test_case_03(self):
        first = self.sink.admit(1, [record("a", 1), record("b", 1)], revision="r1")
        second = self.sink.admit(2, [record("a", 2), record("c", 1)], revision="r2")
        previous = self.publish([first], 1).json()
        base = publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT)
        pointer_key = base + "published.json"
        pending_key = base + "pending.json"

        def stage(generation):
            content, manifest = catalog.build(self.storage, BUCKET, self.sink,
                tenant_id=TENANT, project_id=PROJECT, product_id=PRODUCT,
                admission_ids=[first, second], generation=generation)
            version = publisher.store_dataset(self.storage, BUCKET, self.sink,
                                              content=content, manifest=manifest)
            return manifest, version

        manifest, version = stage(2)
        source_key = self.sink.manifests[TENANT, PROJECT, second][0]["objects"][0]["key"]
        source = self.storage.objects[BUCKET, source_key]
        data_key = base + f"versions/{version}/evidence.parquet"
        data = self.storage.objects[BUCKET, data_key]
        del self.storage.objects[BUCKET, source_key]
        with self.assertRaisesRegex(RuntimeError, "not found"):
            publisher.publish(self.storage, BUCKET, self.sink, manifest=manifest, authorize=lambda manifest: True)
        self.storage.objects[BUCKET, source_key] = source + b"tampered"
        with self.assertRaisesRegex(ValueError, "pinned input digest"):
            publisher.publish(self.storage, BUCKET, self.sink, manifest=manifest, authorize=lambda manifest: True)
        self.storage.objects[BUCKET, source_key] = source
        self.storage.objects[BUCKET, data_key] = data + b"tampered"
        with self.assertRaisesRegex(ValueError, "pinned dataset object digest"):
            publisher.publish(self.storage, BUCKET, self.sink, manifest=manifest, authorize=lambda manifest: True)
        self.storage.objects[BUCKET, data_key] = data
        self.assertEqual(publisher.document(self.storage, BUCKET, pointer_key)[0], previous)

        def before_commit(key):
            if key == pointer_key:
                raise RuntimeError("before pointer barrier")

        self.storage.before_put = before_commit
        with self.assertRaisesRegex(RuntimeError, "before pointer barrier"):
            publisher.publish(self.storage, BUCKET, self.sink, manifest=manifest, authorize=lambda manifest: True)
        self.storage.before_put = None
        self.assertEqual(publisher.document(self.storage, BUCKET, pointer_key)[0], previous)
        self.assertEqual(publisher.document(self.storage, BUCKET, pending_key)[0]["state"], "pending")
        recovered = self.publish([first, second], 2)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["dataset_version"], version)
        self.assertEqual(publisher.document(self.storage, BUCKET, pending_key)[0]["state"], "completed")

        next_manifest, next_version = stage(3)

        def after_commit(key):
            if key == pointer_key:
                raise RuntimeError("after pointer barrier")

        self.storage.after_put = after_commit
        with self.assertRaisesRegex(RuntimeError, "after pointer barrier"):
            publisher.publish(self.storage, BUCKET, self.sink, manifest=next_manifest, authorize=lambda manifest: True)
        self.storage.after_put = None
        self.assertEqual(publisher.document(self.storage, BUCKET, pointer_key)[0]["dataset_version"], next_version)
        self.assertEqual(publisher.document(self.storage, BUCKET, pending_key)[0]["state"], "pending")
        writes = self.storage.writes
        restarted = self.publish([first, second], 3)
        self.assertEqual(restarted.status_code, 200, restarted.text)
        self.assertEqual(restarted.json()["dataset_version"], next_version)
        self.assertEqual(self.storage.writes, writes + 1)
        self.assertEqual(self.publish([first], 1).json()["dataset_version"], next_version)
        self.assertEqual(self.read_version(previous["dataset_version"])[0]["generation"], 1)
        self.assertEqual(self.read_version(version)[0]["generation"], 2)
        self.assertEqual(self.read_version(next_version)[0]["generation"], 3)
        disabled = FastAPI()
        disabled.include_router(dataset_router(self.authority, self.sink, enabled=lambda: False))
        self.assertEqual(TestClient(disabled).post("/internal/v2/datasets/publish", json={
            "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
            "admission_ids": [first], "generation": 1}).status_code, 403)
        self.assertEqual(publisher.document(self.storage, BUCKET, pointer_key)[0]["dataset_version"], next_version)

    def test_recovery_checks_pending_sources_not_request_sources(self):
        first = self.sink.admit(1, [record("a", 1)], revision="r1")
        previous = self.publish([first], 1).json()
        pointer_key = publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT) + "published.json"

        def interrupt(key):
            if key == pointer_key:
                raise RuntimeError("before pointer")

        self.storage.before_put = interrupt
        with self.assertRaisesRegex(RuntimeError, "before pointer"):
            self.publish([first], 2)
        self.storage.before_put = None
        second = self.sink.admit(2, [{**record("b", 1), "source_connection_id": "source-b"}], revision="r2")
        self.sink.manifests[TENANT, PROJECT, second][0]["sources"] = ["source-b"]
        checked = []

        def grant(*args):
            checked.append(args[-1])
            return args[-1] == "source-b"

        self.authority.grant = grant
        response = self.publish([second], 1)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn("source-a", checked)
        self.assertEqual(publisher.document(self.storage, BUCKET, pointer_key)[0], previous)

    def test_typed_and_untyped_identities_remain_distinct_across_batches(self):
        rows = [{**record("shared", 1), "record_type": kind} for kind in ("test_run", "source_evidence")]
        rows.append(record("shared", 1))
        first = self.sink.admit(1, rows, revision="r1")
        replacement = {**record("shared", 2), "record_type": "test_run"}
        second = self.sink.admit(2, [replacement], revision="r2")
        response = self.publish([first, second], 2)
        self.assertEqual(response.status_code, 200, response.text)
        _, visible = self.read_version(response.json()["dataset_version"])
        self.assertEqual({(row["record_type"], row["admission_id"]) for row in visible},
                         {("", first), ("source_evidence", first), ("test_run", second)})


class AdmittedCatalogTest(unittest.TestCase):
    def setUp(self):
        import test_capture_contract as capture

        self.capture = capture
        self.fixture = capture.CaptureContractTests("test_case_01")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.admission = self.fixture.fixture
        from registry_runtime import GatewayAuthority

        app = FastAPI()
        authority = GatewayAuthority("https://gateway.example", opener=self.admission.gateway.open)
        app.include_router(dataset_router(authority, self.admission.sink, enabled=lambda: True))
        self.client = TestClient(app)

    def publish(self, admissions):
        capture = self.capture
        response = self.client.post("/internal/v2/datasets/publish", json={
            "tenant_id": capture.TENANT, "project_id": capture.PROJECT,
            "product_id": capture.PRODUCT, "admission_ids": admissions, "generation": 1,
        }, headers={"Authorization": "Bearer accepted"})
        self.assertEqual(response.status_code, 200, response.text)
        base = publisher.prefix(self.admission.sink, capture.TENANT, capture.PROJECT, capture.PRODUCT)
        path = base + "versions/" + response.json()["dataset_version"] + "/"
        manifest = json.loads(self.admission.storage._file(path + "manifest.json").read_bytes())
        content = self.admission.storage._file(path + "evidence.parquet").read_bytes()
        self.assertEqual(checksum(content), manifest["objects"][0]["sha256"])
        return manifest, parquet.read_table(io.BytesIO(content)).to_pylist()

    def test_real_requirements_and_ci_producers_publish_without_added_fields(self):
        requirements, requirement_rows = self.fixture.publish(self.capture.requirement())
        ci, ci_rows = self.fixture.publish(self.capture.ci())
        manifest, rows = self.publish([requirements["admission_id"], ci["admission_id"]])
        self.assertEqual(len(rows), len(requirement_rows) + len(ci_rows))
        self.assertEqual({row["record_type"] for row in rows if row["record_id"] == "run-42/1"},
                         {"test_run", "source_evidence"})
        self.assertEqual([item["mapping_versions"] for item in manifest["inputs"]], [[], []])
        self.assertEqual([item["mapping_status"] for item in manifest["inputs"]],
                         ["not_recorded", "not_recorded"])
        expected = {catalog.encoded(row) for row in requirement_rows + ci_rows}
        self.assertEqual({row["record_json"].encode() for row in rows}, expected)

    def test_real_admission_nested_and_declared_sources_survive_publication(self):
        import test_admission_contract as admission

        self.admission.gateway.bindings.append(
            {"status": "healthy", "selection": {"connection_ref": {"id": "nested-source"}}})
        row = {"tenant_id": admission.TENANT, "project_id": admission.PROJECT,
               "source_connection_id": "nested-source", "record_id": "child",
               "story_ref": {"tenant_id": admission.TENANT, "project_id": admission.PROJECT,
                             "source_connection_id": admission.SOURCE, "record_id": "parent"}}
        content = catalog.encoded(row) + b"\n"
        created = self.admission.start(content)
        self.assertEqual(created.status_code, 201, created.text)
        self.admission.uploaded(created, content)
        session_id = created.json()["session_id"]
        finalized = self.admission.request("POST", admission.BASE + f"/upload-sessions/{session_id}/finalize")
        self.assertEqual(finalized.status_code, 201, finalized.text)
        self.assertEqual(set(self.admission.manifest(session_id)[0]["sources"]),
                         {admission.SOURCE, "nested-source"})
        _, rows = self.publish([session_id])
        self.assertEqual(json.loads(rows[0]["record_json"]), row)


class SchedulerRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.storage = MemoryStorage()
        self.sink = CommittedAdmissions(self.storage)
        self.authority = FixtureAuthority()
        self.now = datetime(2026, 10, 1, tzinfo=UTC)
        self.revision = 1
        self.actor = "first-human"
        self.grants = ["grant-a", "grant-b"]
        self.allowed = True
        self.lose_response = False
        self.requests = []
        self.jobs = {}
        self.authority.authenticate = lambda header: (
            header[7:], {"org_id": TENANT, "user_id": header[7:].removeprefix("token-for-")})
        self.authority.grant = lambda *args: self.allowed
        self.authority.get = self.get

    def get(self, path, token):
        if "/collection-jobs/" in path:
            return {"project_id": PROJECT, "product_id": PRODUCT,
                    "state": self.authority.jobs[path.rsplit("/", 1)[-1]]}
        return {"revision": self.revision}

    def admit(self, request, timeout):
        body = json.loads(request.data)
        actor = request.get_header("Authorization")
        revision = request.get_header("If-profile-revision")
        key = (actor, request.get_header("Idempotency-key"))
        self.requests.append((actor, revision, body))
        if revision != str(self.revision):
            raise HTTPError(request.full_url, 409, "invalid_collection_selection", {}, io.BytesIO())
        if key in self.jobs:
            job_id, prior = self.jobs[key]
            if prior != (revision, body):
                raise HTTPError(request.full_url, 409, "idempotency_conflict", {}, io.BytesIO())
        else:
            job_id = "job-" + str(len(self.jobs) + 1)
            self.jobs[key] = (job_id, (revision, body))
            self.authority.jobs[job_id] = "running"
        if self.lose_response:
            raise TimeoutError("successful native response lost")
        return io.BytesIO(json.dumps({"job_id": job_id}).encode())

    def tick(self, *, sources=None, enabled=True):
        app = FastAPI()
        app.include_router(schedule_router(self.authority, self.sink, enabled=lambda: enabled,
            clock=lambda: self.now, opener=self.admit,
            selection=lambda: {"tenant_id": TENANT, "project_id": PROJECT,
                               "product_id": PRODUCT, "sources": sources if sources is not None else ["source-a", "source-b"],
                               "grant_ids": self.grants}))
        return TestClient(app, raise_server_exceptions=False).post(
            "/internal/v2/datasets/slots/tick", headers={"Authorization": "Bearer token-for-" + self.actor})

    def ledger(self, day):
        return next(json.loads(body) for (_, key), body in self.storage.objects.items()
                    if key.endswith(day + ".json"))

    def test_disabled_and_independent_selection_use_shared_cardinality(self):
        self.grants = ["grant-a"]
        disabled = self.tick(sources=["source-a"], enabled=False)
        self.assertEqual((disabled.status_code, disabled.json()["detail"]), (403, "schedule_disabled"))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.storage.objects, {})
        for count in (1, 2, 20):
            sources = [f"gitlab-source-{index}" for index in range(count)]
            self.grants = [f"grant-{index}" for index in range(count)]
            with self.subTest(count=count):
                started = self.tick(sources=sources)
                self.assertEqual(started.status_code, 200, started.text)
                self.assertEqual(started.json()["state"], "started")
                self.assertEqual(self.requests[-1][2]["grant_ids"], sorted(self.grants))
                before = len(self.requests)
                self.assertEqual(self.tick(sources=list(reversed(sources))).json(), started.json())
                self.assertEqual(len(self.requests), before)
        before = len(self.requests)
        writes = self.storage.writes
        for sources, grants in (([], []), (["source-a"] * 2, ["grant-a", "grant-b"]),
                                (["source-a", "source-b"], ["grant-a"]),
                                (["source-a", "source-b"], ["grant-a"] * 2),
                                ([f"source-{index}" for index in range(21)], [f"grant-{index}" for index in range(21)])):
            self.grants = grants
            with self.subTest(sources=sources, grants=grants):
                denied = self.tick(sources=sources)
                self.assertEqual((denied.status_code, denied.json()["detail"]), (403, "access_denied"))
                self.assertEqual(len(self.requests), before)
                self.assertEqual(self.storage.writes, writes)

    def lose_first_response(self):
        self.lose_response = True
        self.assertGreaterEqual(self.tick().status_code, 500)
        self.assertEqual(len(self.jobs), 1)
        self.lose_response = False

    def test_lost_response_replays_frozen_cutoff_and_grants(self):
        self.lose_first_response()
        self.now += timedelta(seconds=1)
        self.grants = ["replacement-a", "replacement-b"]
        recovered = self.tick()
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["state"], "started")
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertEqual(len(self.jobs), 1)
        self.assertNotIn("token-for-", json.dumps(self.ledger("2026-10-01")))
        self.now += timedelta(days=1)
        self.assertEqual(self.tick().json()["reason"], "overlap")

    def test_different_actor_cannot_replay_an_uncertain_slot(self):
        self.lose_first_response()
        self.actor = "second-human"
        self.assertEqual(self.tick().status_code, 403)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.jobs), 1)
        self.actor = "first-human"
        self.assertEqual(self.tick().json()["job_id"], "job-1")

    def test_profile_change_cannot_turn_uncertain_job_into_missed_slot(self):
        self.lose_first_response()
        self.revision = 2
        self.now += timedelta(seconds=1)
        self.assertEqual(self.tick().status_code, 503)
        self.assertEqual(self.requests[0], self.requests[1])
        self.assertEqual(self.ledger("2026-10-01")["state"], "submitting")
        self.now += timedelta(days=1)
        self.assertEqual(self.tick().status_code, 503)
        self.assertEqual(len(self.jobs), 1)
        self.revision = 1
        self.assertEqual(self.tick().json()["reason"], "overlap")

    def test_revocation_does_not_forget_an_uncertain_job(self):
        self.lose_first_response()
        self.allowed = False
        self.assertEqual(self.tick().status_code, 403)
        self.assertEqual(self.ledger("2026-10-01")["state"], "submitting")
        self.allowed = True
        self.now += timedelta(days=1)
        self.assertEqual(self.tick().json()["reason"], "overlap")
        self.assertEqual(len(self.jobs), 1)

    def test_abandoned_unsent_claim_does_not_block_later_days(self):
        def crash(key):
            if key.endswith("active.json"):
                raise RuntimeError("crash before native admission")

        self.storage.after_put = crash
        self.assertGreaterEqual(self.tick().status_code, 500)
        self.storage.after_put = None
        self.assertEqual(len(self.jobs), 0)
        self.now += timedelta(days=1)
        result = self.tick()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["state"], "started")
        self.assertEqual(self.ledger("2026-10-01")["reason"], "abandoned")
        self.assertEqual(len(self.jobs), 1)

    def test_uncertain_earlier_slot_reconciles_before_new_admission(self):
        self.lose_first_response()
        self.now += timedelta(days=1)
        result = self.tick()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["reason"], "overlap")
        self.assertEqual(self.ledger("2026-10-01")["state"], "started")
        self.assertEqual(len(self.jobs), 1)
        self.authority.jobs["job-1"] = "succeeded"
        self.now += timedelta(days=1)
        self.assertEqual(self.tick().json()["state"], "started")
        self.assertEqual(len(self.jobs), 2)

    def test_crash_after_submitting_marker_recovers_across_midnight(self):
        def crash(key):
            if key.endswith("2026-10-01.json") and self.ledger("2026-10-01")["state"] == "submitting":
                raise RuntimeError("crash before native effect")

        self.storage.after_put = crash
        self.assertGreaterEqual(self.tick().status_code, 500)
        self.storage.after_put = None
        self.assertEqual(len(self.jobs), 0)
        self.now += timedelta(days=1)
        self.assertEqual(self.tick().json()["reason"], "overlap")
        self.assertEqual(self.ledger("2026-10-01")["state"], "started")
        self.assertEqual(len(self.jobs), 1)

    def test_delayed_rejection_cannot_erase_a_successful_replay(self):
        admit = self.admit

        def delayed(request, timeout):
            self.admit = admit
            recovered = self.tick()
            self.assertEqual(recovered.status_code, 200, recovered.text)
            raise HTTPError(request.full_url, 409, "stale_profile", {}, io.BytesIO())

        self.admit = delayed
        self.assertEqual(self.tick().status_code, 503)
        self.assertEqual(self.ledger("2026-10-01")["state"], "started")
        self.now += timedelta(days=1)
        self.assertEqual(self.tick().json()["reason"], "overlap")
        self.assertEqual(len(self.jobs), 1)


if __name__ == "__main__":
    unittest.main()
