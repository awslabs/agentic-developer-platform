"""Selected Jira snapshots traverse receipt-authorized admission into Events."""

import asyncio
import base64
import hashlib
import json
import pathlib
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from jsonschema import Draft202012Validator, FormatChecker

from modules.insights.tests import test_story_runtime
from modules.insights.tests.test_admission_contract import AdmissionS3

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCHEMA = Draft202012Validator(json.loads((ROOT / "schemas/tracker-snapshot-v1.json").read_text()), format_checker=FormatChecker())
RECEIVED = datetime(2026, 11, 23, 12, tzinfo=UTC)


class TimedS3(AdmissionS3):
    def get_object(self, **kwargs):
        return {**super().get_object(**kwargs), "LastModified": RECEIVED}

    def paginate(self, **kwargs):
        for page in super().paginate(**kwargs):
            yield {"Contents": [{**item, "LastModified": RECEIVED} for item in page["Contents"]]}


class JiraSnapshotTest(unittest.TestCase):
    def setUp(self):
        from s3_admission import S3Admission
        from insights.worker.events import events_router

        self.fixture = test_story_runtime.StoryPublicationTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.store = TimedS3(self.fixture.directory.name)
        self.fixture.sink = S3Admission(self.fixture.store, "example-bucket", "example-key")
        self.fixture.source = {"CellID": "cell-a", "TenantID": "tenant-a", "ProjectID": "project-a",
                               "Tool": "jira", "ConnectionID": "source-a", "Scope": "100:91"}
        self.fixture.scope["story_history"] = False
        self.fixture.scope["jira_snapshot"] = True
        source = {**self.fixture.source, "FeedMode": "backlog.issue_snapshot.v1", "BindingGeneration": 1}
        key = json.dumps(source, separators=(",", ":"))
        self.fixture.scope["source_keys"] = [key]
        self.fixture.scope["source_bindings"] = {key: {"id": "binding-a", "generation": 1, "revision": 1}}
        environment = patch.dict("os.environ", {"INSIGHTS_PIPELINE_CURSOR_SECRET": "fixture-secret"})
        environment.start()
        self.addCleanup(environment.stop)

        class Viewer:
            allowed = True
            revoke_after_first = False
            tracker_checks = 0

            def authenticate(self, authorization):
                return "fixture-token", {"org_id": "tenant-a", "user_id": "viewer-a"}

            def grant(self, token, actor, tenant, project, product, source, reference=None):
                if source == "source-a":
                    self.tracker_checks += 1
                    if self.revoke_after_first and self.tracker_checks > 1:
                        return False
                return ((tenant, project, product) == ("tenant-a", "project-a", "product-a") and
                        (source == "adp.profile" or source == "source-a" and self.allowed and
                         reference == {"record_type": "tracker", "record_id": "100:91"}))

        self.viewer = Viewer()
        self.fixture.app.include_router(events_router(self.viewer, self.fixture.sink, enabled=lambda: True))

    def observation(self, native_id, status, updated, marker):
        native = {"id": str(native_id), "key": f"APP-{native_id}",
                  "self": f"https://jira.example.test/rest/api/3/issue/{native_id}",
                  "fields": {"project": {"id": "100", "key": "APP"}, "summary": f"Issue {native_id}",
                             "status": {"name": status}, "security": None,
                             "created": "2026-11-01T00:00:00Z", "updated": updated}}
        raw = json.dumps(native, separators=(",", ":")).encode()
        key = {**self.fixture.source, "Kind": "issue", "NativeID": str(native_id)}
        decoded = {"Key": key, "Revision": updated, "FieldMap": "provider-native-v1", "Native": native,
                   "Title": f"Issue {native_id}", "OriginalStatus": status,
                   "CommonStatus": "done" if status == "Done" else "todo",
                   "CreatedAt": "2026-11-01T00:00:00Z", "UpdatedAt": updated}
        normalized = json.dumps(decoded, separators=(",", ":")).encode()
        receipt = self.fixture.scope["receipt"]
        observation = {"source_native_key": key,
                       "source_ref": {"tenant_id": "tenant-a", "project_id": "project-a",
                                      "source_connection_id": "source-a", "record_type": "issue",
                                      "record_id": str(native_id), "record_revision": updated},
                       "source_revision": updated,
                       "source_snapshot": {"batch_id": receipt["batch_id"], "generation": 1,
                                           "manifest_sha256": receipt["content_digest"], "item_sha256": marker * 64},
                       "native_bytes": base64.b64encode(raw).decode(), "native_sha256": hashlib.sha256(raw).hexdigest(),
                       "normalized_bytes": base64.b64encode(normalized).decode(),
                       "normalized_sha256": hashlib.sha256(normalized).hexdigest(),
                       "field_map_version": "provider-native-v1", "source_policy_version": "policy-a"}
        observation["subject_ref"] = dict(observation["source_ref"])
        return {"item_sha256": marker * 64, "observation": observation}

    def body(self, *items):
        receipt = self.fixture.scope["receipt"]
        receipt["items"] = len(items)
        page = {"batch_id": receipt["batch_id"], "manifest_sha256": receipt["content_digest"],
                "complete": True, "items": list(items)}
        return {"generation": 1, "pages": [{"page": page,
                "policies": [{"item_sha256": item["item_sha256"], "descriptor_sha256": "c" * 64} for item in items]}]}

    def publish(self, body):
        async def call():
            async with AsyncClient(transport=ASGITransport(app=self.fixture.app), base_url="http://test") as client:
                return await client.post("/internal/v1/jira-snapshots/publish",
                                         params={"tenant_id": "tenant-a", "job_id": "job-a"},
                                         headers={"Authorization": "Bearer " + "t" * 43}, json=body)

        return asyncio.run(call())

    def read_events(self, **window):
        response = self.events_response(**window)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def events_response(self, start="2026-11-01T00:00:00Z", end="2026-11-24T00:00:00Z"):
        async def call():
            async with AsyncClient(transport=ASGITransport(app=self.fixture.app), base_url="http://test") as client:
                return await client.get("/internal/v2/events", params={
                    "tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                    "start": start, "end": end,
                }, headers={"Authorization": "Bearer fixture-token"})

        return asyncio.run(call())

    def next_window(self, end, batch, digest):
        self.fixture.scope["window"]["end"] = end
        self.fixture.scope["receipt"]["batch_id"] = batch
        self.fixture.scope["receipt"]["content_digest"] = digest

    def test_ci_04_01_initial_and_updated_snapshots_reach_events(self):
        first = self.body(self.observation(7, "To Do", "2026-11-20T12:00:00Z", "b"),
                          self.observation(8, "To Do", "2026-11-20T13:00:00Z", "d"))
        published = self.publish(first)
        self.assertEqual(published.status_code, 200, published.text)
        manifests = list(pathlib.Path(self.fixture.directory.name).rglob("uploads/manifests/*.json"))
        self.assertEqual(len(manifests), 2)
        records = [json.loads(self.fixture.store.get_object(
            Key=json.loads(path.read_text())["objects"][0]["key"])["Body"].read()) for path in manifests]
        for record in records:
            SCHEMA.validate(record)
        self.assertEqual({(row["native_id"], row["status"], row["record_revision"]) for row in records},
                         {("7", "To Do", "2026-11-20T12:00:00Z"), ("8", "To Do", "2026-11-20T13:00:00Z")})
        self.assertEqual({row["source_url"] for row in records},
                         {f"https://jira.example.test/rest/api/3/issue/{native_id}" for native_id in (7, 8)})
        self.assertEqual({(row["event_type"], row["status"]) for row in self.read_events()["items"]},
                         {("tracker_snapshot", "To Do")})

        self.fixture.scope["window"]["end"] = "2026-11-22T14:03:00Z"
        self.fixture.scope["receipt"]["batch_id"] = "02020202-0202-0202-0202-020202020202"
        self.fixture.scope["receipt"]["content_digest"] = "f" * 64
        changed = self.body(self.observation(7, "Done", "2026-11-22T12:00:00Z", "e"))
        self.assertEqual(self.publish(changed).status_code, 200)
        events = self.read_events()["items"]
        self.assertEqual({(event["record_id"], event["record_revision"], event["status"]) for event in events},
                         {("jira:100:91:issue:7", "2026-11-20T12:00:00Z", "To Do"),
                          ("jira:100:91:issue:8", "2026-11-20T13:00:00Z", "To Do"),
                          ("jira:100:91:issue:7", "2026-11-22T12:00:00Z", "Done")})

    def test_ci_04_02_old_and_duplicate_batches_keep_current_revision(self):
        self.next_window("2026-11-23T14:00:00Z", "01010101-0101-0101-0101-010101010101", "a" * 64)
        latest = self.body(self.observation(7, "Done", "2026-11-22T12:00:00Z", "b"))
        first = self.publish(latest)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.publish(latest).json(), first.json())

        self.next_window("2026-11-23T15:00:00Z", "02020202-0202-0202-0202-020202020202", "d" * 64)
        old = self.body(self.observation(7, "To Do", "2026-11-20T12:00:00Z", "e"))
        self.assertEqual(self.publish(old).status_code, 200)

        self.next_window("2026-11-23T16:00:00Z", "03030303-0303-0303-0303-030303030303", "f" * 64)
        repeated = self.body(self.observation(7, "Done", "2026-11-22T12:00:00Z", "c"))
        replay = self.publish(repeated)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.next_window("2026-11-23T17:00:00Z", "04040404-0404-0404-0404-040404040404", "1" * 64)
        old_again = self.body(self.observation(7, "To Do", "2026-11-20T12:00:00Z", "2"))
        self.assertEqual(self.publish(old_again).status_code, 200)
        conflicting = self.body(self.observation(7, "In Progress", "2026-11-20T12:00:00Z", "3"))
        self.assertEqual(self.publish(conflicting).status_code, 409)
        manifests = list(pathlib.Path(self.fixture.directory.name).rglob("uploads/manifests/*.json"))
        self.assertEqual(len(manifests), 2)
        records = [json.loads(self.fixture.store.get_object(
            Key=json.loads(path.read_text())["objects"][0]["key"])["Body"].read()) for path in manifests]
        self.assertEqual({(record["record_revision"], record["history_start"]) for record in records},
                         {("2026-11-22T12:00:00Z", "2026-11-23T14:00:00Z"),
                          ("2026-11-20T12:00:00Z", "2026-11-23T15:00:00Z")})
        events = self.read_events()["items"]
        self.assertEqual([(event["record_revision"], event["status"]) for event in events],
                         [("2026-11-22T12:00:00Z", "Done"), ("2026-11-20T12:00:00Z", "To Do")])
        self.assertEqual(len({event["id"] for event in events}), 2)

    def test_ci_04_02_fractional_revision_precedes_whole_second_replay(self):
        latest = self.body(self.observation(7, "Done", "2026-11-20T12:00:00.100Z", "b"),
                           self.observation(8, "Done", "2026-11-20T12:00:00.100Z", "c"))
        self.assertEqual(self.publish(latest).status_code, 200)
        self.next_window("2026-11-23T15:00:00Z", "02020202-0202-0202-0202-020202020202", "d" * 64)
        older = self.body(self.observation(7, "To Do", "2026-11-20T12:00:00Z", "e"))
        self.assertEqual(self.publish(older).status_code, 200)
        self.assertEqual(self.publish(older).status_code, 200)
        events = self.read_events()["items"]
        self.assertEqual([(event["event_time"], event["status"]) for event in events],
                         [("2026-11-20T12:00:00.100000Z", "Done"),
                          ("2026-11-20T12:00:00.100000Z", "Done"), ("2026-11-20T12:00:00Z", "To Do")])
        self.assertEqual([event["id"] for event in events[:2]],
                         sorted((event["id"] for event in events[:2]), reverse=True))
        self.assertEqual(len({event["id"] for event in events}), 3)

    def test_ci_04_03_foreign_scope_and_revocation_release_no_records(self):
        foreign = self.body(self.observation(7, "To Do", "2026-11-20T12:00:00Z", "b"))
        foreign["pages"][0]["page"]["items"][0]["observation"]["source_native_key"]["Scope"] = "100:92"
        self.assertEqual(self.publish(foreign).status_code, 422)
        foreign_project = self.body(self.observation(7, "To Do", "2026-11-20T12:00:00Z", "b"))
        observation = foreign_project["pages"][0]["page"]["items"][0]["observation"]
        native = json.loads(base64.b64decode(observation["native_bytes"]))
        native["fields"]["project"]["id"] = "999"
        raw = json.dumps(native, separators=(",", ":")).encode()
        observation["native_bytes"] = base64.b64encode(raw).decode()
        observation["native_sha256"] = hashlib.sha256(raw).hexdigest()
        self.assertEqual(self.publish(foreign_project).status_code, 422)
        self.assertEqual(list(pathlib.Path(self.fixture.directory.name).rglob("uploads/manifests/*.json")), [])
        self.fixture.active = False
        self.assertEqual(self.publish(self.body(self.observation(7, "To Do", "2026-11-20T12:00:00Z", "b"))).status_code, 403)
        self.assertEqual(list(pathlib.Path(self.fixture.directory.name).rglob("uploads/manifests/*.json")), [])
        self.fixture.active = True
        valid = self.body(self.observation(7, "To Do", "2026-11-20T12:00:00Z", "b"))
        self.assertEqual(self.publish(valid).status_code, 200)
        self.viewer.allowed = False
        denied = self.read_events()
        self.assertEqual((denied["items"], denied["sources"], denied["event_types"]), ([], [], []))
        self.viewer.allowed = True
        self.viewer.tracker_checks = 0
        self.viewer.revoke_after_first = True
        self.assertEqual(self.events_response().status_code, 403)

    def test_ci_04_03_missing_changelog_never_invents_history_or_links(self):
        observation = self.observation(7, "Done", "2026-11-20T12:00:00Z", "b")
        body = self.body(observation)
        self.assertEqual(self.publish(body).status_code, 200)
        manifest, = pathlib.Path(self.fixture.directory.name).rglob("uploads/manifests/*.json")
        record = json.loads(self.fixture.store.get_object(
            Key=json.loads(manifest.read_text())["objects"][0]["key"])["Body"].read())
        SCHEMA.validate(record)
        self.assertEqual(record["history_coverage"], "observations_only")
        self.assertEqual(record["history_start"], self.fixture.scope["window"]["end"])
        self.assertEqual(set(record["gaps"]), {"prior_changelog_unavailable", "transition_history_unavailable",
                                              "requirements_acceptance_unavailable"})
        self.assertFalse({"transitions", "work_links", "requirements_acceptance", "story_events"} & record.keys())
        self.assertEqual([(item["event_type"], item["status"]) for item in self.read_events()["items"]],
                         [("tracker_snapshot", "Done")])

    def test_ci_04_03_source_dates_must_match_sealed_native_issue(self):
        item = self.observation(7, "Done", "2026-11-20T12:00:00Z", "b")
        observation = item["observation"]
        decoded = json.loads(base64.b64decode(observation["normalized_bytes"]))
        decoded["CreatedAt"] = "2026-11-02T00:00:00Z"
        normalized = json.dumps(decoded, separators=(",", ":")).encode()
        observation["normalized_bytes"] = base64.b64encode(normalized).decode()
        observation["normalized_sha256"] = hashlib.sha256(normalized).hexdigest()
        self.assertEqual(self.publish(self.body(item)).status_code, 422)
        self.assertEqual(list(pathlib.Path(self.fixture.directory.name).rglob("uploads/manifests/*.json")), [])
