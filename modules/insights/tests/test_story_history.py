"""Selected story lineage is additive to the existing admission contract."""

import base64
import hashlib
import json
import unittest
from pathlib import Path

from modules.insights.adapters.story_history import map_records
from modules.insights.datasets.catalog import RECORD_SCHEMA, record_sources


TIME = "2026-11-21T14:03:00Z"
SELECTED = dict(tenant_id="tenant-a", project_id="project-a", source_connection_id="source-a",
                source_system="github", scope="42", observed_at=TIME)


def native(kind, identifier, *, parent="", review_sha="", merge_sha=""):
    raw = json.dumps({"id": identifier, "state": "closed"}, separators=(",", ":")).encode()
    return {"Kind": kind, "ID": str(identifier), "Revision": TIME, "Title": "Selected story",
            "Status": "closed", "Created": "2026-11-20T11:00:00Z", "Updated": TIME,
            "Merged": TIME if merge_sha else None, "Private": False,
            "Raw": base64.b64encode(raw).decode(),
            "Story": {"SourceID": "42", "ParentID": parent, "NativeID": str(identifier),
                      "NativeNumber": "3", "RevisionKind": "provider_updated_at",
                      "HistoricalMembership": "unknown", "ReviewedSHA": review_sha,
                      "HeadSHA": "", "MergeSHA": merge_sha,
                      "Gaps": ["earlier_body_unavailable"] if kind == "story_issue" else []}}


class StoryHistoryTest(unittest.TestCase):
    def test_selected_revisions_map_to_additive_six_field_refs(self):
        reviewed = "a" * 40
        merged = "b" * 40
        source = [native("story_issue", 100), native("story_merge", 200, parent="100", merge_sha=merged),
                  native("story_review", 300, parent="200", review_sha=reviewed)]
        records = map_records(source, **SELECTED)
        self.assertEqual(len(records), 3)
        self.assertEqual([record["native_id"] for record in records], ["100", "200", "300"])
        self.assertEqual(records[2]["reviewed_sha"], reviewed)
        self.assertEqual(records[1]["merge_sha"], merged)
        self.assertEqual(records[2]["parent_native_id"], "200")
        self.assertNotIn("parent_ref", records[2])
        for record, item in zip(records, source):
            self.assertTrue(RECORD_SCHEMA.is_valid(record))
            self.assertEqual(record_sources(record, "tenant-a", "project-a"), {"source-a"})
            self.assertEqual(record["historical_membership"], "unknown")
            self.assertEqual(record["native_sha256"], hashlib.sha256(base64.b64decode(item["Raw"])).hexdigest())
            self.assertEqual(set(record["lineage_ref"]), {"tenant_id", "project_id", "source_connection_id",
                                                          "record_type", "record_id", "record_revision"})
        self.assertEqual(records[0]["gaps"], ["earlier_body_unavailable"])

    def test_reject_foreign_or_unqualified_native_identity(self):
        source = native("story_issue", 100)
        for mutate in (lambda item: item["Story"].update(SourceID="43"),
                       lambda item: item["Story"].update(NativeID="101"),
                       lambda item: item.update(Kind="workflow_run"),
                       lambda item: item["Story"].update(HistoricalMembership="selected"),
                       lambda item: item.update(Raw=base64.b64encode(b'{"id":101}').decode())):
            item = json.loads(json.dumps(source))
            mutate(item)
            with self.subTest(item=item), self.assertRaises(ValueError):
                map_records([item], **SELECTED)

    def test_duplicate_native_revision_is_not_an_admission(self):
        issue = native("story_issue", 100)
        with self.assertRaisesRegex(ValueError, "duplicate native revision"):
            map_records([issue, issue], **SELECTED)

    def test_gitlab_note_keeps_unsupported_approval_and_commit_gaps(self):
        note = native("story_note", 77, parent="200")
        note["Status"] = "approved this merge request"
        note["Story"]["Gaps"] = ["reviewed_commit_unavailable", "approval_history_unavailable"]
        record, = map_records([note], **{**SELECTED, "source_system": "gitlab"})
        self.assertEqual(record["state"], "approved this merge request")
        self.assertEqual(record["reviewed_sha"], "")
        self.assertEqual(record["gaps"], ["reviewed_commit_unavailable", "approval_history_unavailable"])
        self.assertTrue(RECORD_SCHEMA.is_valid(record))

    def test_source_denial(self):
        from modules.insights.tests.test_story_runtime import StoryPublicationTest

        fixture = StoryPublicationTest()
        fixture.setUp()
        try:
            body = fixture.two_selected_repositories()
            old_key = fixture.scope["source_keys"][1]
            other = json.loads(old_key)
            other["ConnectionID"] = "source-b"
            new_key = json.dumps(other, separators=(",", ":"))
            fixture.scope["source_keys"][1] = new_key
            fixture.scope["source_bindings"][new_key] = fixture.scope["source_bindings"].pop(old_key)
            second = body["pages"][0]["page"]["items"][1]["observation"]
            second["source_native_key"]["ConnectionID"] = "source-b"
            second["source_ref"]["source_connection_id"] = "source-b"
            second["subject_ref"]["source_connection_id"] = "source-b"
            bad = json.loads(json.dumps(body))
            bad["pages"][0]["page"]["items"][1]["observation"]["source_native_key"]["ProjectID"] = "project-b"
            denied = fixture.publish(bad)
            self.assertEqual(denied.status_code, 422, denied.text)
            self.assertEqual(list(Path(fixture.directory.name).rglob("uploads/manifests/*.json")), [])

            admitted = fixture.publish(body)
            self.assertEqual(admitted.status_code, 200, admitted.text)
            manifests = list(Path(fixture.directory.name).rglob("uploads/manifests/*.json"))
            self.assertEqual(len(manifests), 2)
            records = [json.loads(fixture.store.get_object(
                Key=json.loads(path.read_text())["objects"][0]["key"])["Body"].read()) for path in manifests]
            identities = {(item["source_connection_id"], item["source_scope"], item["record_id"], item["native_id"])
                          for item in records}
            self.assertEqual(identities, {("source-a", "42", "github:42:story_issue:100", "100"),
                                          ("source-b", "43", "github:43:story_issue:100", "100")})
            self.assertTrue(all(item["project_id"] == "project-a" for item in records))

            fixture.active = False
            revoked = fixture.publish(body)
            self.assertEqual(revoked.status_code, 403, revoked.text)
            self.assertEqual(len(list(Path(fixture.directory.name).rglob("uploads/manifests/*.json"))), 2)
        finally:
            fixture.doCleanups()

    def test_replay_and_limits(self):
        from modules.insights.tests.test_story_runtime import StoryPublicationTest

        fixture = StoryPublicationTest()
        fixture.setUp()
        try:
            incomplete = fixture.body()
            page = incomplete["pages"][0]["page"]
            page["complete"] = False
            page["next_cursor"] = page["items"][-1]["item_sha256"]
            self.assertEqual(fixture.publish(incomplete).status_code, 422)
            self.assertEqual(list(Path(fixture.directory.name).rglob("uploads/sessions/*.json")), [])
            original_commit = fixture.sink.commit_upload

            def lost_response(session, manifest):
                original_commit(session, manifest)
                raise RuntimeError("receipt response lost")

            fixture.sink.commit_upload = lost_response
            with self.assertRaisesRegex(RuntimeError, "receipt response lost"):
                fixture.publish(fixture.body())
            fixture.sink.commit_upload = original_commit
            manifests = list(Path(fixture.directory.name).rglob("uploads/manifests/*.json"))
            self.assertEqual(len(manifests), 1)
            sealed = manifests[0].read_bytes()
            admitted = fixture.publish(fixture.body())
            self.assertEqual(admitted.status_code, 200, admitted.text)
            self.assertEqual(manifests[0].read_bytes(), sealed)
            receipt = json.loads(sealed)["receipt"]
            self.assertEqual(receipt["state"], "admitted")
            self.assertEqual(admitted.json()["dataset_version"], hashlib.sha256(json.dumps(
                [fixture.scope["receipt"]["content_digest"], receipt["digest"]],
                separators=(",", ":")).encode()).hexdigest())
            replay = fixture.publish(fixture.next_window())
            self.assertEqual(replay.status_code, 200, replay.text)
            changed = fixture.next_window()
            observation = changed["pages"][0]["page"]["items"][0]["observation"]
            decoded = json.loads(base64.b64decode(observation["normalized_bytes"]))
            decoded["Title"] = "Conflicting bytes at the same revision"
            data = json.dumps(decoded, separators=(",", ":")).encode()
            observation["normalized_bytes"] = base64.b64encode(data).decode()
            observation["normalized_sha256"] = hashlib.sha256(data).hexdigest()
            self.assertEqual(fixture.publish(changed).status_code, 409)
            self.assertEqual(manifests[0].read_bytes(), sealed)
            self.assertEqual(len(list(Path(fixture.directory.name).rglob("uploads/manifests/*.json"))), 1)
            manifest = json.loads(manifests[0].read_text())
            record = json.loads(fixture.store.get_object(Key=manifest["objects"][0]["key"])["Body"].read())
            self.assertEqual(record["ingested_at"], TIME)
            self.assertEqual(record["record_revision"], TIME)
            expected_bytes = base64.b64decode(native("story_issue", 100)["Raw"])
            self.assertEqual(record["native_sha256"], hashlib.sha256(expected_bytes).hexdigest())
        finally:
            fixture.doCleanups()


if __name__ == "__main__":
    unittest.main()
