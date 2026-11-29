"""SCN-CONT-02: sealed provider pages survive replay and reach received Events."""

import base64
import copy
import hashlib
import importlib
import io
import json
import sys
import tempfile
import threading
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT.parent),
    str(ROOT / "emitter"),
    str(ROOT / "worker"),
    str(ROOT / "tests"),
]

deployment_router = importlib.import_module("deployment_runtime").deployment_router
EventReader = importlib.import_module("insights.worker.events").EventReader
S3Admission = importlib.import_module("s3_admission").S3Admission
AdmissionS3 = importlib.import_module("test_admission_contract").AdmissionS3
GatewayAuthority = importlib.import_module("registry_runtime").GatewayAuthority
go_json = importlib.import_module("insights.pipelines.publisher")._go_json

NOW = datetime(2026, 11, 25, 12, tzinfo=UTC)


class TimedStorage(AdmissionS3):
    def get_object(self, **kwargs):
        return {**super().get_object(**kwargs), "LastModified": NOW}

    def paginate(self, **kwargs):
        for page in super().paginate(**kwargs):
            yield {
                "Contents": [{**item, "LastModified": NOW} for item in page["Contents"]]
            }


def digest(value):
    return hashlib.sha256(value).hexdigest()


def policy_descriptor(observation, item_digest):
    identity = copy.deepcopy(observation["subject_ref"])
    descriptor = {
        "schema_version": "evidence-policy/1.0",
        "observation_sha256": digest(go_json(observation)),
        "item_sha256": item_digest,
        "envelope": {
            "envelope_version": 1,
            "identity": identity,
            "realm_id": "realm-a",
            "realm_revision": 1,
            "descriptor_digest": "d" * 64,
            "required_policies": [
                {"ref": name, "revision": 1, "visibility": "shared", "audience_expression": "team-a"}
                for name in ("source-readers", "execution-evidence")
            ],
            "dependency_identities": [identity],
            "dependency_versions": [
                {"identity": identity, "revision": 1, "metadata_digest": "e" * 64}
            ],
            "audience": "shared",
        },
        "descriptor_sha256": "",
    }
    descriptor["descriptor_sha256"] = digest(go_json(descriptor))
    return descriptor


class DeploymentPublicationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.storage = TimedStorage(directory.name)
        self.sink = S3Admission(self.storage, "example-bucket", "example-key")
        self.source = {
            "CellID": "cell-a",
            "TenantID": "tenant-a",
            "ProjectID": "project-a",
            "Tool": "github",
            "ConnectionID": "source-a",
            "Scope": "42",
            "FeedMode": "repository.deployments.v1",
            "BindingGeneration": 2,
        }
        source_key = json.dumps(self.source, separators=(",", ":"))
        self.scope = {
            "tenant_id": "tenant-a",
            "project_id": "project-a",
            "product_id": "product-a",
            "consumer": "registered-worker",
            "cell_id": "cell-a",
            "story_history": False,
            "feed_mode": "repository.deployments.v1",
            "source_keys": [source_key],
            "source_bindings": {
                source_key: {"id": "binding-a", "generation": 2, "revision": 1}
            },
            "receipt": {
                "batch_id": "01010101-0101-0101-0101-010101010101",
                "content_digest": "a" * 64,
                "items": 2,
            },
        }
        self.enabled = True

        def gateway(request, timeout):
            if (
                not self.enabled
                or request.get_header("Authorization") != "Bearer " + "t" * 43
            ):
                raise ValueError("revoked")
            return io.BytesIO(json.dumps(self.scope).encode())

        self.gateway = gateway
        self.restart()

    def restart(self):
        self.app = FastAPI()
        self.app.include_router(
            deployment_router(
                "https://gateway.example",
                self.sink,
                enabled=lambda: True,
                opener=self.gateway,
            )
        )

    def body(self, *, second_state="success", split=False, native_commit=None, status_count=2):
        repository_url = "https://api.github.com/repos/example-org/example-repo"
        if self.source["Tool"] == "gitlab":
            repository_url = None
            deployment = {
                "id": 220,
                "environment": {"name": "development"},
                "created_at": "2026-11-01T10:00:00Z",
            }
            statuses = [
                {
                    **deployment,
                    "status": second_state,
                    "updated_at": "2026-11-01T10:05:00Z",
                }
            ]
        else:
            deployment = {
                "id": 91,
                "repository_url": repository_url,
                "url": repository_url + "/deployments/91",
                "environment": "development",
                "sha": "a" * 40,
                "created_at": "2026-11-01T10:00:00Z",
            }
            statuses = [
                {
                    "id": 101,
                    "deployment_url": deployment["url"],
                    "state": "failure",
                    "created_at": "2026-11-01T10:02:00Z",
                },
                {
                    "id": 102,
                    "deployment_url": deployment["url"],
                    "state": second_state,
                    "created_at": "2026-11-01T10:05:00Z",
                },
            ]
        if status_count > 2:
            statuses.extend({**statuses[-1], "id": 103 + index} for index in range(status_count - 2))
        items, policies = [], []
        for status in statuses:
            native = {
                "provider": self.source["Tool"],
                "source_native_id": self.source["Scope"],
                "source_repository_url": repository_url,
                "deployment": deployment,
                "status": status,
            }
            if native_commit is not None:
                native["commit"] = native_commit
            raw = json.dumps(native, separators=(",", ":")).encode()
            revision = digest(raw)
            record_id = f"{deployment['id']}:{status['id']}:{revision[:16]}"
            key = {
                **{
                    field: self.source[field]
                    for field in (
                        "CellID",
                        "TenantID",
                        "ProjectID",
                        "Tool",
                        "ConnectionID",
                        "Scope",
                    )
                },
                "Kind": "deployment_observation",
                "NativeID": record_id,
            }
            reference = {
                "tenant_id": "tenant-a",
                "project_id": "project-a",
                "source_connection_id": "source-a",
                "record_type": "deployment_observation",
                "record_id": record_id,
                "record_revision": revision,
            }
            sha = digest(raw)
            item_digest = "b" * 64 if status["id"] == 101 else "c" * 64
            observation = {
                "source_native_key": key,
                "source_ref": reference,
                "subject_ref": reference,
                "source_revision": revision,
                "source_snapshot": {
                    "batch_id": self.scope["receipt"]["batch_id"],
                    "generation": 1,
                    "manifest_sha256": "a" * 64,
                    "item_sha256": item_digest,
                },
                "binding": copy.deepcopy(next(iter(self.scope["source_bindings"].values()))),
                "native_bytes": base64.b64encode(raw).decode(),
                "normalized_bytes": base64.b64encode(raw).decode(),
                "native_sha256": sha,
                "normalized_sha256": sha,
                "field_map_version": "repository-deployments/1",
                "source_policy_version": "1",
            }
            items.append({"item_sha256": item_digest, "observation": observation})
            policies.append(policy_descriptor(observation, item_digest))
        batches = (
            [(items, policies)]
            if not split
            else [(items[:1], policies[:1]), (items[1:], policies[1:])]
        )
        return {
            "generation": 1,
            "pages": [
                {
                    "page": {
                        "batch_id": self.scope["receipt"]["batch_id"],
                        "manifest_sha256": "a" * 64,
                        "items": page_items,
                        "complete": index == len(batches) - 1,
                        "next_cursor": page_items[-1]["item_sha256"]
                        if index < len(batches) - 1
                        else "",
                    },
                    "policies": page_policies,
                }
                for index, (page_items, page_policies) in enumerate(batches)
            ],
        }

    def publish(self, body):
        return TestClient(self.app).post(
            "/internal/v1/deployments/publish?tenant_id=tenant-a&job_id=job-a",
            json=body,
            headers={"Authorization": "Bearer " + "t" * 43},
        )

    def rows(self):
        return EventReader(
            self.sink, lambda source, scope: source == "source-a", "fixture-secret"
        ).read(
            tenant_id="tenant-a",
            project_id="project-a",
            product_id="product-a",
            viewer_id="registered-worker",
            start="2026-11-01T00:00:00Z",
            end="2026-11-30T00:00:00Z",
        )

    def test_replay_changed_revision_and_revoked_scope(self):
        first = self.publish(self.body())
        self.assertEqual(first.status_code, 200, first.text)
        self.restart()
        self.assertEqual(self.publish(self.body(split=True)).json(), first.json())
        rows = self.rows()["items"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["history_count"], 2)
        self.assertEqual({event["status"] for event in rows[0]["history"]}, {"failed", "succeeded"})
        self.assertEqual({row["event_type"] for row in rows}, {"deployment_attempt"})
        changed = self.publish(self.body(second_state="failure"))
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(len(self.rows()["items"]), 1)
        self.assertEqual(self.rows()["items"][0]["history_count"], 3)
        self.enabled = False
        self.assertEqual(self.publish(self.body()).status_code, 403)
        self.assertEqual(
            EventReader(self.sink, lambda *_: False, "fixture-secret").read(
                tenant_id="tenant-a",
                project_id="project-a",
                product_id="product-a",
                viewer_id="registered-worker",
                start="2026-11-01T00:00:00Z",
                end="2026-11-30T00:00:00Z",
            )["items"],
            [],
        )
        self.assertEqual(len(self.rows()["items"]), 1)
        self.assertEqual(self.rows()["items"][0]["history_count"], 3)

    def test_expired_uncommitted_uploads_recover_without_rewriting_terminal_evidence(self):
        admission = importlib.import_module("deployment_runtime").UploadSessions
        original = admission.upload
        saved = []
        def expire(admitter, token, actor, project_id, session_id, index, data):
            session = self.sink.upload_session(actor["org_id"], project_id, session_id)[0]
            self.sink.set_upload_state(session, "expired")
            saved.append(session)
            return original(admitter, token, actor, project_id, session_id, index, data)
        with patch.object(admission, "upload", new=expire):
            self.assertEqual(self.publish(self.body()).status_code, 422)
        self.assertTrue(saved)
        first = self.publish(self.body())
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.publish(self.body()).json(), first.json())
        self.assertEqual(self.rows()["items"][0]["history_count"], 2)
        for session in saved:
            self.assertEqual(self.sink.upload_state(session), "expired")
            self.assertIsNone(self.sink.upload_manifest("tenant-a", "project-a", session["session_id"]))

    def test_terminal_revocation_and_quarantine_do_not_receive_fresh_sessions(self):
        admission = importlib.import_module("deployment_runtime").UploadSessions
        original = admission.upload
        for state, status in (("revoked", 403), ("quarantined", 422)):
            with self.subTest(state=state):
                self.setUp()
                def reject(admitter, token, actor, project_id, session_id, index, data):
                    session = self.sink.upload_session(actor["org_id"], project_id, session_id)[0]
                    self.sink.set_upload_state(session, state)
                    return original(admitter, token, actor, project_id, session_id, index, data)
                with patch.object(admission, "upload", new=reject):
                    self.assertEqual(self.publish(self.body()).status_code, status)
                count = len(list(self.directory.rglob("uploads/sessions/*.json")))
                self.assertEqual(self.publish(self.body()).status_code, status)
                self.assertEqual(len(list(self.directory.rglob("uploads/sessions/*.json"))), count)

    def test_bounded_parallel_admissions_preserve_replay_digest(self):
        body = self.body(status_count=24)
        self.scope["receipt"]["items"] = 24
        admission = importlib.import_module("deployment_runtime").UploadSessions
        original = admission.create
        barrier = threading.Barrier(8, timeout=10)
        lock = threading.Lock()
        active = peak = 0

        def concurrent_create(*args, **kwargs):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                barrier.wait()
                return original(*args, **kwargs)
            finally:
                with lock:
                    active -= 1

        with patch.object(admission, "create", concurrent_create):
            first = self.publish(body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(peak, 8)
        self.assertEqual(len(self.rows()["items"]), 1)
        self.assertEqual(self.rows()["items"][0]["history_count"], 24)
        self.restart()
        replay = self.publish(body)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(len(self.rows()["items"]), 1)
        self.assertEqual(self.rows()["items"][0]["history_count"], 24)

    def test_foreign_source_rejected_without_admission(self):
        body = self.body()
        body["pages"][0]["page"]["items"][0]["observation"]["source_native_key"][
            "Scope"
        ] = "43"
        self.assertEqual(self.publish(body).status_code, 422)
        self.assertFalse(list(self.directory.rglob("uploads/manifests/*.json")))

    def test_changed_bytes_under_original_seal_rejected_without_admission(self):
        original = self.body()
        self.assertEqual(self.publish(original).status_code, 200)
        stored = {path: path.read_bytes() for path in self.directory.rglob("*") if path.is_file()}
        forged = copy.deepcopy(original)
        observation = forged["pages"][0]["page"]["items"][0]["observation"]
        native = json.loads(base64.b64decode(observation["native_bytes"]))
        native["status"]["state"] = "success"
        raw = json.dumps(native, separators=(",", ":")).encode()
        revision = digest(raw)
        native_id = f"91:101:{revision[:16]}"
        for field in ("native_bytes", "normalized_bytes"):
            observation[field] = base64.b64encode(raw).decode()
        for field in ("native_sha256", "normalized_sha256", "source_revision"):
            observation[field] = revision
        observation["source_native_key"]["NativeID"] = native_id
        for field in ("source_ref", "subject_ref"):
            observation[field].update(record_id=native_id, record_revision=revision)
        result = self.publish(forged)
        self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(len(self.rows()["items"]), 1)
        self.assertEqual(self.rows()["items"][0]["history_count"], 2)
        self.assertEqual(stored, {path: path.read_bytes() for path in self.directory.rglob("*") if path.is_file()})

    def test_invalid_policy_or_stale_binding_rejected_before_upload(self):
        for failure in ("missing_policy", "observation_digest", "descriptor_digest", "identity", "binding", "batch"):
            with self.subTest(failure=failure):
                body = self.body()
                authorized = body["pages"][0]
                observation = authorized["page"]["items"][0]["observation"]
                policy = authorized["policies"][0]
                if failure == "missing_policy":
                    del policy["envelope"]
                elif failure == "observation_digest":
                    policy["observation_sha256"] = "0" * 64
                elif failure == "descriptor_digest":
                    policy["descriptor_sha256"] = "0" * 64
                elif failure == "identity":
                    policy["envelope"]["identity"]["source_connection_id"] = "other-source"
                    policy["descriptor_sha256"] = ""
                    policy["descriptor_sha256"] = digest(go_json(policy))
                else:
                    if failure == "binding":
                        observation["binding"]["revision"] += 1
                    else:
                        observation["source_snapshot"]["batch_id"] = "other-batch"
                    authorized["policies"][0] = policy_descriptor(observation, policy["item_sha256"])
                result = self.publish(body)
                self.assertEqual(result.status_code, 422, result.text)
                self.assertFalse([path for path in self.directory.rglob("*") if path.is_file()])

    def test_events_require_exact_repository_binding_on_shared_connection(self):
        self.assertEqual(self.publish(self.body()).status_code, 200)
        bindings = [
            {"status": "healthy", "selection": {"connection_ref": {"id": "source-a"}, "native_id": scope}}
            for scope in ("42", "43")
        ]

        def gateway(request, timeout):
            if request.full_url.endswith("/bindings"):
                return io.BytesIO(json.dumps({"items": bindings, "next_cursor": None}).encode())
            return io.BytesIO(json.dumps({"tenant_id": "tenant-a", "project_id": "project-a"}).encode())

        authority = GatewayAuthority("https://gateway.example", opener=gateway)

        def allowed(source, scope):
            return authority.grant(
                "token", {"org_id": "tenant-a"}, "tenant-a", "project-a", "product-a", source,
                {"record_type": "repository", "record_id": scope} if scope else None,
            )

        def read():
            return EventReader(self.sink, allowed, "fixture-secret").read(
                tenant_id="tenant-a", project_id="project-a", product_id="product-a",
                viewer_id="registered-worker", start="2026-11-01T00:00:00Z", end="2026-11-30T00:00:00Z",
            )

        before = read()
        self.assertEqual(len(before["items"]), 1)
        self.assertEqual(before["items"][0]["history_count"], 2)
        self.assertEqual({row["source_scope"] for row in before["items"]}, {"42"})
        self.assertEqual(before["sources"], ["source-a"])
        bindings.pop(0)
        self.assertTrue(allowed("source-a", "43"))
        self.assertFalse(allowed("source-a", "42"))
        after = read()
        self.assertEqual((after["items"], after["sources"], after["event_types"]), ([], [], []))

    def test_gitlab_detail_admits_only_selected_project(self):
        self.source["Tool"], self.source["Scope"] = "gitlab", "5"
        source_key = json.dumps(self.source, separators=(",", ":"))
        self.scope["source_keys"] = [source_key]
        self.scope["source_bindings"] = {
            source_key: {"id": "binding-a", "generation": 2, "revision": 1}
        }
        self.scope["receipt"]["items"] = 1
        first = self.publish(self.body())
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(len(self.rows()["items"]), 1)
        changed = self.publish(self.body(second_state="failed"))
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(len(self.rows()["items"]), 1)
        self.assertEqual(self.rows()["items"][0]["history_count"], 2)
        foreign = self.body()
        raw = base64.b64decode(
            foreign["pages"][0]["page"]["items"][0]["observation"]["native_bytes"]
        )
        self.assertNotIn("project_id", json.loads(raw)["deployment"])
        self.assertEqual(json.loads(raw)["source_native_id"], "5")
        self.scope["source_keys"] = []
        self.assertEqual(self.publish(foreign).status_code, 403)
