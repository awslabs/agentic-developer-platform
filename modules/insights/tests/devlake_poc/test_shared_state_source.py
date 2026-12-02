"""Shared-data observations through cleanup, private restart and native SQL."""

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_campaign_cleanup import CampaignFixture
from modules.insights.tests.devlake_poc.test_workload_source import IntentStore

import infrastructure_source
import operating_batch_source
import publish
import shared_state_source as source


def configuration(directory):
    ca = Path(directory) / "ca.pem"
    ca.write_text("fixture-only")
    return {"database": {"host": "db.example.rds.amazonaws.com", "database": "adp", "cell": "shared",
                         "resource_id": "cluster-EXAMPLE", "username": "reader", "writer_username": "writer",
                         "ca_path": str(ca), "region": "us-east-1", "account": "123456789012",
                         "role": "observer-role", "worker_role": "worker-role", "label": "selected-reader"},
            "relations": ["public.shared_fixture"]}


class SharedCleanupTests(CampaignFixture):
    def setUp(self):
        super().setUp()
        _, client = self.store()
        self.private = IntentStore()
        self.private.objects[(self.campaign_id, self.source_revision, "initial")] = client.snapshot
        self.private.parent = hashlib.sha256(client.snapshot).hexdigest()
        self.sources = {"campaign_id": self.campaign_id, "source_revision": self.source_revision,
                        "windows": {f"window-{index:02}": {key: {"source_revision": self.source_revision}
                                                          for key in ("collection", "profile")}
                                    for index in range(12)}, "shared_state": configuration(self.temporary.name)}
        self.state = {"database": "adp", "reader": "reader", "relations": {"public.shared_fixture": {
            "oid": 12345, "columns_sha256": "c" * 64, "data": {"rows": 2, "sha256": "d" * 64}}}}
        self.state["authorization"] = {"schema_version": "shared-authorization/1", "sha256": "a" * 64,
                                       "role_count": 2, "membership_count": 0, "policy_count": 0}
        self.state["definitions"] = {"schema_version": "shared-table-definitions/1", "sha256": "e" * 64,
                                     "entry_count": 1}
        self.state["sequences"] = {"schema_version": "shared-table-sequences/2", "sha256": "b" * 64,
                                   "sequence_count": 1, "readable_count": 1}
        self.state["catalog"] = {"schema_version": "shared-relation-catalog/1", "sha256": "9" * 64,
                                 "schema_count": 1, "relation_count": 2, "table_count": 1, "selected_table_count": 1}
        self.state["programs"] = {"schema_version": "shared-program-definitions/1", "sha256": "8" * 64,
                                  "entry_count": 7}
        operating_batch_source.publish_inventory(self.sources, self.private, self.campaign_id, self.source_revision)
        self.observations = []
        for replacement in (mock.patch.object(publish, "broker", side_effect=self.broker),
                            mock.patch.object(source.collection_result_source.subprocess, "run", side_effect=self.execute)):
            replacement.start()
            self.addCleanup(replacement.stop)

    def broker(self, label, *arguments):
        self.assertEqual(label, "selected-reader")
        if arguments[:2] == ("aws", "sts"):
            return json.dumps({"Account": self.account,
                               "Arn": f"arn:aws:sts::{self.account}:assumed-role/observer-role/fixture"})
        self.assertEqual(arguments[:3], ("aws", "rds", "generate-db-auth-token"))
        return "private-fixture-token"

    def execute(self, arguments, **options):
        if b"jsonb_build_object('sequences'," in options["input"]:
            return subprocess.CompletedProcess(arguments, 0, json.dumps({"sequences": [
                {"oid": 54321, "schema": "public", "name": "fixture_id_seq", "readable": True}]}).encode())
        self.observations.append(copy.deepcopy(self.state))
        self.assertEqual(arguments[0], "psql")
        self.assertEqual(options["env"]["PGSSLMODE"], "verify-full")
        self.assertEqual(options["env"]["PGPASSWORD"], "private-fixture-token")
        self.assertIn("default_transaction_read_only=on", options["env"]["PGOPTIONS"])
        self.assertIn(b"SET LOCAL row_security = off", options["input"])
        self.assertEqual(options["stderr"], subprocess.DEVNULL)
        return subprocess.CompletedProcess(arguments, 0, json.dumps(self.state).encode())

    def run_cleanup(self, mode="scheduled", action="probe"):
        event = "schedule" if mode == "scheduled" else "workflow_dispatch"
        sources = Path(self.temporary.name) / "sources.json"
        sources.write_text(json.dumps(self.sources))
        sources.chmod(0o600)
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": event,
                                         "FEATURE_DEVLAKE_CONNECTORS_ENABLED": "false",
                                         "ADP_DEVLAKE_CAMPAIGN_ID": self.campaign_id,
                                         "ADP_DEVLAKE_CAMPAIGN_REVISION": self.source_revision}), \
                mock.patch.object(self.checkpoint_store, "Store", return_value=self.private), \
                mock.patch.object(sys, "argv", ["campaign_cleanup.py", "--config", str(self.config),
                    "--source-config", str(sources), "--campaign-id", self.campaign_id,
                    "--revision", self.source_revision, "--mode", mode, "--action", action]):
            self.cleanup.main()

    def observed(self):
        sources = Path(self.temporary.name) / "sources.json"
        sources.write_text(json.dumps(self.sources))
        sources.chmod(0o600)
        with mock.patch.object(infrastructure_source.finalize, "revision", return_value=self.revision), \
                mock.patch.object(infrastructure_source.finalize, "aws", self.aws), \
                mock.patch.object(self.checkpoint_store, "Store", return_value=self.private):
            return infrastructure_source.collect({"source_revision": self.revision, "optional_cleanup": {
                "campaign_sources": str(sources), "campaign_store": str(self.config)}}, self.revision, "finalized")

    def test_cleanup_and_independent_restart_read_the_same_pinned_tables(self):
        self.run_cleanup()
        self.assertEqual(len(self.observations), 1)
        self.assertEqual(self.record["finalization_requested"]["reason"], "expiry")
        self.assertIn("finalization_complete", self.record)
        self.assertEqual(len(self.deletions), 1)
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.private.objects), self.private.parent
        self.private = fresh
        self.run_cleanup()
        self.assertEqual(len(self.observations), 1)
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["authorization_status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["definitions_status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["sequences_status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["programs_status"], "unchanged")
        self.assertEqual(source.cleanup_outcome(cleanup), "pass")
        self.assertEqual(len(self.observations), 2)
        self.assertNotIn("private-fixture-token", json.dumps(cleanup))
        self.assertNotIn("shared_fixture", json.dumps(cleanup))

    def test_changed_data_fails_without_claiming_attribution_or_full_qualification(self):
        self.run_cleanup("manual", "failure")
        self.state["relations"]["public.shared_fixture"]["data"]["sha256"] = "f" * 64
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["status"], "changed")
        self.assertEqual(source.cleanup_outcome(cleanup), "fail")
        self.assertEqual(self.record["finalization_requested"]["reason"], "failure")

    def test_catalog_change_survives_private_restart_and_keeps_original_baseline(self):
        self.run_cleanup()
        baseline = self.record["shared_state_baseline_sha256"]
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.private.objects), self.private.parent
        self.private = fresh
        self.state["catalog"].update(sha256="f" * 64, relation_count=3, table_count=2)
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(self.record["shared_state_baseline_sha256"], baseline)
        self.assertEqual(cleanup["shared_state"]["catalog_status"], "changed")
        self.assertEqual(cleanup["shared_state"]["table_coverage"], "selected-tables-only")
        self.assertEqual(source.cleanup_outcome(cleanup), "fail")

    def test_complete_table_and_owned_digest_absence_earn_cleanup_but_partial_coverage_does_not(self):
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["catalog_status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["table_coverage"], "all-tables-selected")
        self.assertEqual(source.cleanup_outcome(cleanup), "pass")
        self.state["catalog"]["table_count"] = 2
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        baseline["state"]["catalog"] = copy.deepcopy(self.state["catalog"])
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["catalog_status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["table_coverage"], "selected-tables-only")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_remaining_untagged_image_or_unavailable_digest_readback_prevents_full_cleanup(self):
        self.run_cleanup()
        self.untagged["api"] = [self.digest]
        measured = self.observed()["observations"]["cleanup"]
        self.assertEqual(measured["untagged_digests"]["repositories"]["api"]["status"], "present")
        self.assertEqual(source.cleanup_outcome(measured), "fail")
        self.untagged["api"] = []
        with mock.patch.object(infrastructure_source.finalize_artifacts, "untagged_inventory",
                               side_effect=OSError("registry unavailable")):
            measured = self.observed()["observations"]["cleanup"]
        self.assertEqual(measured["untagged_digests"]["repositories"]["api"]["status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(measured), "not-run")

    def test_legacy_snapshot_cannot_gain_catalog_coverage_after_cleanup(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        del baseline["state"]["catalog"]
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(json.loads(self.private.objects[key]), baseline)
        self.assertEqual(cleanup["shared_state"]["catalog_status"], "unavailable")
        self.assertEqual(cleanup["shared_state"]["table_coverage"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")
        self.state["relations"]["public.shared_fixture"]["data"]["sha256"] = "f" * 64
        self.assertEqual(source.cleanup_outcome(self.observed()["observations"]["cleanup"]), "fail")

    def test_missing_catalog_before_cleanup_stays_unavailable_after_restart(self):
        catalog = self.state.pop("catalog")
        self.run_cleanup()
        self.assertIn("finalization_complete", self.record)
        baseline = self.record["shared_state_baseline_sha256"]
        self.state["catalog"] = catalog
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(self.record["shared_state_baseline_sha256"], baseline)
        self.assertEqual(cleanup["shared_state"]["catalog_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_invalid_or_truncated_catalog_cannot_mean_unchanged(self):
        self.run_cleanup()
        original = copy.deepcopy(self.state["catalog"])
        for change in ({"sha256": "invalid"}, {"schema_version": "foreign"}, {"schema_count": 0},
                       {"relation_count": source.MAX_CATALOG_ROWS + 1}, {"schema_count": source.MAX_CATALOG_ROWS + 1},
                       {"selected_table_count": 0}, {"selected_table_count": True}, {"table_count": 3}):
            self.state["catalog"] = {**original, **change}
            with self.subTest(change=change):
                cleanup = self.observed()["observations"]["cleanup"]
                self.assertEqual(cleanup["shared_state"]["catalog_status"], "unavailable")
                self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_catalog_failure_cannot_be_hidden_or_given_unavailable_coverage(self):
        self.run_cleanup()
        self.state["catalog"]["sha256"] = "f" * 64
        cleanup = self.observed()["observations"]["cleanup"]
        for change in ({"status": "unchanged"}, {"table_coverage": "unavailable"}, {"table_coverage": "invented"}):
            altered = copy.deepcopy(cleanup)
            altered["shared_state"].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "shared state measurement"):
                source.cleanup_outcome(altered)

    def test_program_change_survives_interrupted_cleanup_and_private_restart(self):
        self.interrupted = 1
        self.private.lost_ack = True
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.run_cleanup()
        baseline = self.record["shared_state_baseline_sha256"]
        self.state["programs"]["sha256"] = "f" * 64
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.private.objects), self.private.parent
        self.private = fresh
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(self.record["shared_state_baseline_sha256"], baseline)
        self.assertEqual(len(self.observations), 2)
        self.assertEqual(cleanup["shared_state"]["programs_status"], "changed")
        self.assertEqual(cleanup["shared_state"]["status"], "changed")
        self.assertEqual(source.cleanup_outcome(cleanup), "fail")

    def test_program_snapshot_restores_in_a_fresh_interpreter_without_writes(self):
        self.run_cleanup()
        program = """
import json
import sys
from unittest import mock
sys.path.insert(0, sys.argv[1])
from modules.insights.tests.devlake_poc.test_workload_source import IntentStore
import shared_state_source
payload = json.load(sys.stdin)
store = IntentStore()
store.parent = payload['parent']
store.objects = {tuple(key): value.encode() for key, value in payload['objects']}
with mock.patch.object(store, 'put_object', side_effect=AssertionError('unexpected write')):
    proof = shared_state_source.observe(payload['config'], store, payload['record'], read=lambda config: payload['state'])
print(json.dumps(proof, sort_keys=True))
"""
        repo = str(Path(source.__file__).resolve().parents[4])
        for status in ("unchanged", "changed"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as empty:
                if status == "changed":
                    self.state["programs"]["sha256"] = "f" * 64
                payload = {"config": self.sources, "record": self.record, "state": self.state,
                           "parent": self.private.parent,
                           "objects": [[list(key), value.decode()] for key, value in self.private.objects.items()]}
                with subprocess.Popen([sys.executable, "-c", program, repo], cwd=empty,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                    stdout, stderr = child.communicate(json.dumps(payload).encode(), timeout=30)
                self.assertEqual(child.returncode, 0, stderr.decode())
                proof = json.loads(stdout)
                self.assertEqual(proof["programs_status"], status)
                self.assertEqual(proof["baseline_sha256"], self.record["shared_state_baseline_sha256"])
                self.assertEqual(source.cleanup_outcome({"shared_state": proof}),
                                 "fail" if status == "changed" else "not-run")

    def test_legacy_snapshot_does_not_invent_program_proof_or_hide_known_changes(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        del baseline["state"]["programs"]
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        self.state["programs"]["sha256"] = "f" * 64
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(json.loads(self.private.objects[key]), baseline)
        self.assertEqual(cleanup["shared_state"]["status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["programs_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")
        self.state["relations"]["public.shared_fixture"]["data"]["sha256"] = "f" * 64
        self.assertEqual(source.cleanup_outcome(self.observed()["observations"]["cleanup"]), "fail")

    def test_missing_program_baseline_does_not_prevent_cleanup_or_allow_late_capture(self):
        programs = self.state.pop("programs")
        self.run_cleanup()
        baseline = self.record["shared_state_baseline_sha256"]
        self.assertIn("finalization_complete", self.record)
        self.state["programs"] = programs
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(self.record["shared_state_baseline_sha256"], baseline)
        self.assertEqual(cleanup["shared_state"]["programs_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_missing_invalid_or_unbounded_programs_never_mean_unchanged(self):
        self.run_cleanup()
        expected = self.state.pop("programs")
        for changed in (None, {**expected, "sha256": "bad"}, {**expected, "entry_count": True},
                        {**expected, "entry_count": -1}, {**expected, "entry_count": source.MAX_PROGRAM_ROWS + 1},
                        {**expected, "schema_version": "foreign"}, {**expected, "body": "private-body"}):
            with self.subTest(programs=changed):
                if changed is not None:
                    self.state["programs"] = changed
                cleanup = self.observed()["observations"]["cleanup"]
                self.assertEqual(cleanup["shared_state"]["status"], "unavailable")
                self.assertEqual(cleanup["shared_state"]["programs_status"], "unavailable")
                self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_program_failure_cannot_be_hidden_by_an_unchanged_summary(self):
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        cleanup["shared_state"]["programs_status"] = "changed"
        with self.assertRaisesRegex(ValueError, "measurement is invalid"):
            source.cleanup_outcome(cleanup)

    def test_corrupt_program_baseline_refuses_before_cleanup_retries(self):
        self.interrupted = 1
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        baseline["state"]["programs"]["entry_count"] = True
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        deletions = copy.deepcopy(self.deletions)
        with self.assertRaisesRegex(ValueError, "program readback"):
            self.run_cleanup()
        self.assertEqual(self.deletions, deletions)

    def test_changed_authorization_survives_private_restart_without_changing_table_data(self):
        self.run_cleanup()
        before = self.record["shared_state_baseline_sha256"]
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.private.objects), self.private.parent
        self.private = fresh
        self.state["authorization"]["sha256"] = "f" * 64
        self.run_cleanup()
        self.assertEqual(self.record["shared_state_baseline_sha256"], before)
        self.assertEqual(len(self.observations), 1)
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["authorization_status"], "changed")
        self.assertEqual(cleanup["shared_state"]["status"], "changed")
        self.assertEqual(source.cleanup_outcome(cleanup), "fail")

    def test_legacy_data_only_snapshot_is_not_replaced_or_promoted_to_authorization_proof(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        del baseline["state"]["authorization"]
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        self.run_cleanup()
        self.assertEqual(json.loads(self.private.objects[key]), baseline)
        self.assertEqual(len(self.observations), 1)
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["authorization_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")
        self.state["relations"]["public.shared_fixture"]["data"]["sha256"] = "f" * 64
        self.assertEqual(source.cleanup_outcome(self.observed()["observations"]["cleanup"]), "fail")

    def test_missing_authorization_cannot_be_recorded_as_a_new_complete_baseline(self):
        del self.state["authorization"]
        self.run_cleanup()
        self.assertIn("finalization_complete", self.record)
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["status"], "unavailable")
        self.assertEqual(cleanup["shared_state"]["authorization_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_changed_definitions_survive_interrupted_cleanup_and_private_restart(self):
        self.interrupted = 1
        self.private.lost_ack = True
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.run_cleanup()
        before = self.record["shared_state_baseline_sha256"]
        original_data = copy.deepcopy(self.state["relations"])
        self.state["definitions"]["sha256"] = "f" * 64
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.private.objects), self.private.parent
        self.private = fresh
        self.run_cleanup()
        self.assertEqual(self.record["shared_state_baseline_sha256"], before)
        self.assertEqual(len(self.observations), 1)
        self.assertEqual(self.state["relations"], original_data)
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["authorization_status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["definitions_status"], "changed")
        self.assertEqual(cleanup["shared_state"]["status"], "changed")
        self.assertEqual(source.cleanup_outcome(cleanup), "fail")
        self.assertEqual(len(self.deletions), 1)

    def test_legacy_snapshot_does_not_invent_a_definition_baseline_or_hide_data_failure(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        del baseline["state"]["definitions"]
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        self.run_cleanup()
        self.assertEqual(json.loads(self.private.objects[key]), baseline)
        self.assertEqual(len(self.observations), 1)
        self.state["definitions"]["sha256"] = "f" * 64
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["definitions_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")
        self.state["relations"]["public.shared_fixture"]["data"]["sha256"] = "f" * 64
        self.assertEqual(source.cleanup_outcome(self.observed()["observations"]["cleanup"]), "fail")

    def test_missing_definitions_cannot_be_sealed_as_a_new_baseline(self):
        del self.state["definitions"]
        self.run_cleanup()
        self.assertIn("finalization_complete", self.record)
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["status"], "unavailable")
        self.assertEqual(cleanup["shared_state"]["definitions_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_missing_or_invalid_definitions_never_mean_unchanged(self):
        self.run_cleanup()
        expected = self.state.pop("definitions")
        for changed in (None, {**expected, "sha256": "bad"}, {**expected, "entry_count": True},
                        {**expected, "entry_count": 0}, {**expected, "entry_count": source.MAX_DEFINITION_ROWS + 1},
                        {**expected, "schema_version": "foreign"}, {**expected, "extra": True}):
            with self.subTest(definitions=changed):
                if changed is not None:
                    self.state["definitions"] = changed
                cleanup = self.observed()["observations"]["cleanup"]
                self.assertEqual(cleanup["shared_state"]["status"], "unavailable")
                self.assertEqual(cleanup["shared_state"]["definitions_status"], "unavailable")
                self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_definition_failure_cannot_be_hidden_in_an_unchanged_summary(self):
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        cleanup["shared_state"]["definitions_status"] = "changed"
        with self.assertRaisesRegex(ValueError, "measurement is invalid"):
            source.cleanup_outcome(cleanup)

    def test_corrupt_definition_baseline_is_refused_before_cleanup_resumes(self):
        self.interrupted = 1
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        baseline["state"]["definitions"]["entry_count"] = True
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        deletions = copy.deepcopy(self.deletions)
        with self.assertRaisesRegex(ValueError, "definitions readback"):
            self.run_cleanup()
        self.assertEqual(self.deletions, deletions)

    def test_legacy_snapshot_does_not_invent_sequence_state_or_hide_other_changes(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        del baseline["state"]["sequences"]
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        self.run_cleanup()
        self.assertEqual(json.loads(self.private.objects[key]), baseline)
        self.assertEqual(len(self.observations), 1)
        self.state["sequences"]["sha256"] = "f" * 64
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["sequences_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")
        self.state["relations"]["public.shared_fixture"]["data"]["sha256"] = "f" * 64
        self.assertEqual(source.cleanup_outcome(self.observed()["observations"]["cleanup"]), "fail")

    def test_old_sequence_hash_is_not_promoted_or_replaced_after_restart(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        baseline["state"]["sequences"]["schema_version"] = "shared-table-sequences/1"
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.private.objects), self.private.parent
        self.private = fresh
        self.run_cleanup()
        self.assertEqual(json.loads(self.private.objects[key]), baseline)
        self.assertEqual(len(self.observations), 1)
        self.state["sequences"]["sha256"] = "f" * 64
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["status"], "unchanged")
        self.assertEqual(cleanup["shared_state"]["sequences_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")
        self.state["relations"]["public.shared_fixture"]["data"]["sha256"] = "f" * 64
        self.assertEqual(source.cleanup_outcome(self.observed()["observations"]["cleanup"]), "fail")

    def test_old_sequence_hash_cannot_be_sealed_as_a_new_baseline(self):
        self.state["sequences"]["schema_version"] = "shared-table-sequences/1"
        self.run_cleanup()
        self.assertIn("finalization_complete", self.record)
        self.state["sequences"]["schema_version"] = "shared-table-sequences/2"
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["status"], "unavailable")
        self.assertEqual(cleanup["shared_state"]["sequences_status"], "unavailable")

    def test_missing_sequence_observation_does_not_prevent_cleanup_or_allow_late_baseline(self):
        expected = self.state.pop("sequences")
        self.run_cleanup()
        self.assertIn("finalization_complete", self.record)
        self.state["sequences"] = expected
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        self.assertEqual(cleanup["shared_state"]["status"], "unavailable")
        self.assertEqual(cleanup["shared_state"]["sequences_status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_unreadable_foreign_or_unbounded_sequences_never_mean_unchanged(self):
        self.run_cleanup()
        expected = self.state.pop("sequences")
        for changed in (None, {**expected, "sha256": "bad"}, {**expected, "sequence_count": True},
                        {**expected, "readable_count": 0}, {**expected, "readable_count": True},
                        {**expected, "sequence_count": source.MAX_SEQUENCES + 1},
                        {**expected, "schema_version": "foreign"}, {**expected, "extra": True}):
            with self.subTest(sequences=changed):
                if changed is not None:
                    self.state["sequences"] = changed
                cleanup = self.observed()["observations"]["cleanup"]
                self.assertEqual(cleanup["shared_state"]["status"], "unavailable")
                self.assertEqual(cleanup["shared_state"]["sequences_status"], "unavailable")
                self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_sequence_failure_cannot_be_hidden_in_an_unchanged_summary(self):
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        cleanup["shared_state"]["sequences_status"] = "changed"
        with self.assertRaisesRegex(ValueError, "measurement is invalid"):
            source.cleanup_outcome(cleanup)

    def test_corrupt_sequence_baseline_refuses_before_retrying_cleanup(self):
        self.interrupted = 1
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        baseline["state"]["sequences"]["readable_count"] = 0
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        self.record["shared_state_baseline_sha256"] = source.digest(baseline)
        deletions = copy.deepcopy(self.deletions)
        with self.assertRaisesRegex(ValueError, "sequences are unreadable"):
            self.run_cleanup()
        self.assertEqual(self.deletions, deletions)

    def test_invalid_sequence_inventory_cannot_supply_sql_or_duplicate_identities(self):
        row = {"oid": 54321, "schema": "public", "name": "fixture_id_seq", "readable": True}
        for rows in ([{**row, "oid": True}], [{**row, "oid": -1}], [{**row, "oid": 4294967296}],
                     [row, row], [{**row, "oid": 54322}, row], [{**row, "schema": ""}],
                     [{**row, "name": "nul\x00name"}], [{**row, "name": "x" * 64}],
                     [{**row, "readable": False}], [{**row, "extra": "unselected"}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                source.query(self.sources["shared_state"], rows)

    def test_missing_or_invalid_authorization_readback_never_means_unchanged(self):
        self.run_cleanup()
        expected = self.state.pop("authorization")
        for changed in (None, {**expected, "sha256": "bad"}, {**expected, "policy_count": True},
                        {**expected, "role_count": 0}, {**expected, "membership_count": source.MAX_AUTH_ROWS + 1}):
            with self.subTest(authorization=changed):
                if changed is not None:
                    self.state["authorization"] = changed
                cleanup = self.observed()["observations"]["cleanup"]
                self.assertEqual(cleanup["shared_state"]["status"], "unavailable")
                self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_authorization_failure_cannot_be_hidden_in_an_unchanged_summary(self):
        self.run_cleanup()
        cleanup = self.observed()["observations"]["cleanup"]
        cleanup["shared_state"]["authorization_status"] = "changed"
        with self.assertRaisesRegex(ValueError, "measurement is invalid"):
            source.cleanup_outcome(cleanup)

    def test_source_outage_does_not_block_cleanup_or_allow_late_rebaseline(self):
        with mock.patch.object(source, "read_state", side_effect=ValueError("private fixture failure")):
            self.run_cleanup()
        self.assertIn("finalization_complete", self.record)
        self.run_cleanup()
        self.assertEqual(self.observed()["observations"]["cleanup"]["shared_state"]["status"], "unavailable")
        self.assertEqual(self.observations, [])

    def test_interrupted_cleanup_preserves_baseline_and_reconciles_lost_ack(self):
        self.private.lost_ack = True
        self.interrupted = 1
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.run_cleanup()
        before = self.record["shared_state_baseline_sha256"]
        self.run_cleanup()
        self.assertEqual(self.record["shared_state_baseline_sha256"], before)
        self.assertEqual(len(self.observations), 1)
        self.assertEqual(self.observed()["observations"]["cleanup"]["shared_state"]["status"], "unchanged")
        self.assertEqual(len(self.deletions), 1)

    def test_crash_before_snapshot_is_unavailable_and_cleanup_still_resumes(self):
        with mock.patch.object(source, "read_state", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cleanup()
        self.assertEqual(self.deletions, [])
        self.run_cleanup()
        self.assertEqual(self.observed()["observations"]["cleanup"]["shared_state"]["status"], "unavailable")
        self.assertEqual(self.observations, [])

    def test_lost_protected_binding_ack_resumes_without_another_snapshot(self):
        original = self.finalize.aws
        lost = False

        def lose_ack(label, service, operation, *arguments):
            nonlocal lost
            result = original(label, service, operation, *arguments)
            if service == "dynamodb" and operation == "update-item" and not lost and (
                    "shared_state_baseline_sha256" in self.record):
                lost = True
                raise ValueError("protected acknowledgement lost")
            return result

        with mock.patch.object(self.finalize, "aws", side_effect=lose_ack):
            with self.assertRaisesRegex(ValueError, "acknowledgement lost"):
                self.run_cleanup()
            self.assertEqual(self.deletions, [])
            self.run_cleanup()
        self.assertEqual(len(self.observations), 1)
        self.assertEqual(self.observed()["observations"]["cleanup"]["shared_state"]["status"], "unchanged")

    def test_missing_baseline_or_omitted_source_cannot_erase_protected_observation(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        previous = self.private.objects.pop(key)
        with self.assertRaisesRegex(ValueError, "protected ledger"):
            self.observed()
        self.private.objects[key] = previous
        del self.sources["shared_state"]
        with self.assertRaisesRegex(ValueError, "protected cleanup binding"):
            self.observed()

    def test_corrupt_or_foreign_baseline_and_changed_selection_are_rejected(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        previous = self.private.objects[key]
        baseline = json.loads(previous)
        baseline["state"]["relations"]["public.shared_fixture"]["data"]["rows"] = 3
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        with self.assertRaisesRegex(ValueError, "protected ledger"):
            self.observed()
        self.private.objects[key] = previous
        self.sources["shared_state"]["relations"] = ["public.foreign"]
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.observed()

    def test_foreign_incomplete_and_unbounded_source_never_produces_unchanged(self):
        self.run_cleanup()
        original = copy.deepcopy(self.state)
        for changed in ({**original, "database": "foreign"}, {**original, "reader": "writer"},
                        {**original, "relations": {}}, {**original, "relations": {"public.shared_fixture": {
                            **original["relations"]["public.shared_fixture"],
                            "data": {"rows": source.MAX_ROWS + 1, "sha256": "d" * 64}}}}):
            with self.subTest(state=changed):
                self.state = changed
                cleanup = self.observed()["observations"]["cleanup"]
                self.assertEqual(cleanup["shared_state"]["status"], "unavailable")
                self.assertEqual(source.cleanup_outcome(cleanup), "not-run")

    def test_wrong_reader_role_is_refused_before_database_access(self):
        with mock.patch.object(publish, "broker", return_value=json.dumps({
                "Account": self.account, "Arn": f"arn:aws:sts::{self.account}:assumed-role/worker-role/fixture"})):
            with self.assertRaisesRegex(ValueError, "role differs"):
                source.read_state(self.sources["shared_state"])
        self.assertEqual(self.observations, [])


class SharedStatePostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import pgserver
            import psycopg
        except ImportError as error:
            raise unittest.SkipTest("pgserver and psycopg required; maintained collection CI installs both") from error
        cls.psycopg = psycopg
        cls.directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.directory.cleanup)
        cls.server = pgserver.get_server(Path(cls.directory.name) / "data", cleanup_mode="delete")
        cls.addClassCleanup(cls.server.cleanup)

    def setUp(self):
        self.config = configuration(self.directory.name)
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("DROP TABLE IF EXISTS public.shared_fixture")
            connection.execute("CREATE TABLE public.shared_fixture (tenant text, value jsonb)")
            connection.execute("INSERT INTO public.shared_fixture VALUES ('one', '{\"kept\":true}'), ('two', '{}')")
            database, reader = connection.execute("SELECT current_database(), current_user").fetchone()
            self.config["database"].update(database=database, username=reader)

    def read(self, role=None, sequences=None):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            if role:
                connection.execute(self.psycopg.sql.SQL("SET ROLE {}").format(self.psycopg.sql.Identifier(role)))
            if sequences is None:
                inventory = connection.execute(source.sequence_inventory_query(self.config)).fetchone()[0]
                sequences = source.sequence_inventory(inventory)
            cursor = connection.execute(source.query(self.config, sequences))
            while cursor.description is None:
                self.assertTrue(cursor.nextset())
            return source.validate_state(self.config, cursor.fetchone()[0])

    def test_native_snapshot_preserves_duplicates_and_detects_tenant_row_and_column_changes(self):
        baseline = self.read()
        self.assertEqual(baseline, self.read())
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("INSERT INTO public.shared_fixture VALUES ('two', '{}')")
        duplicate = self.read()
        self.assertEqual(duplicate["relations"]["public.shared_fixture"]["data"]["rows"], 3)
        self.assertNotEqual(baseline, duplicate)
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN retained text")
        self.assertNotEqual(duplicate["relations"]["public.shared_fixture"]["columns_sha256"],
                            self.read()["relations"]["public.shared_fixture"]["columns_sha256"])

    def test_native_unselected_table_removal_changes_shared_snapshot(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE TABLE public.shared_catalog_other (retained text)")
        try:
            baseline = self.read()
        finally:
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute("DROP TABLE public.shared_catalog_other")
        observed = self.read()
        self.assertEqual(baseline["relations"], observed["relations"])
        self.assertNotEqual(baseline, observed)

    def create_shared_programs(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE SCHEMA shared_program_fixture")
            connection.execute("CREATE FUNCTION shared_program_fixture.retained() RETURNS text "
                               "LANGUAGE sql AS $$ SELECT 'private-program-body'::text $$")
            connection.execute("CREATE VIEW shared_program_fixture.retained_view AS "
                               "SELECT shared_program_fixture.retained() AS value")
        self.addCleanup(self.drop_shared_programs)

    def drop_shared_programs(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("DROP SCHEMA shared_program_fixture CASCADE")

    def test_native_standalone_routine_replacement_changes_shared_snapshot(self):
        self.create_shared_programs()
        baseline = self.read()
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE OR REPLACE FUNCTION shared_program_fixture.retained() RETURNS text "
                               "LANGUAGE sql AS $$ SELECT 'altered-program-body'::text $$")
        observed = self.read()
        self.assertEqual(baseline["relations"], observed["relations"])
        self.assertEqual(baseline["catalog"], observed["catalog"])
        self.assertNotEqual(baseline, observed)

    def test_native_view_replacement_changes_shared_snapshot(self):
        self.create_shared_programs()
        baseline = self.read()
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE OR REPLACE VIEW shared_program_fixture.retained_view AS "
                               "SELECT 'altered-view-result'::text AS value")
        observed = self.read()
        self.assertEqual(baseline["relations"], observed["relations"])
        self.assertEqual(baseline["catalog"], observed["catalog"])
        self.assertNotEqual(baseline, observed)

    def test_native_program_policy_and_view_options_changes_are_observed(self):
        self.create_shared_programs()
        statements = (
            "ALTER FUNCTION shared_program_fixture.retained() SECURITY DEFINER",
            "ALTER FUNCTION shared_program_fixture.retained() SET search_path TO pg_catalog",
            "ALTER FUNCTION shared_program_fixture.retained() IMMUTABLE",
            "REVOKE EXECUTE ON FUNCTION shared_program_fixture.retained() FROM PUBLIC",
            "GRANT EXECUTE ON FUNCTION shared_program_fixture.retained() TO PUBLIC",
            "ALTER VIEW shared_program_fixture.retained_view SET (security_barrier = true)",
            "GRANT SELECT (value) ON shared_program_fixture.retained_view TO PUBLIC",
            "REVOKE SELECT (value) ON shared_program_fixture.retained_view FROM PUBLIC",
            "GRANT SELECT ON shared_program_fixture.retained_view TO PUBLIC",
            "ALTER VIEW shared_program_fixture.retained_view ALTER COLUMN value SET DEFAULT 'private-default'",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                baseline = self.read()
                with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                    connection.execute(statement)
                observed = self.read()
                self.assertEqual(baseline["relations"], observed["relations"])
                self.assertNotEqual(baseline["programs"], observed["programs"])
                self.assertEqual(observed, self.read())

    def test_native_program_inventory_includes_overloads_procedures_aggregates_and_view_triggers(self):
        self.create_shared_programs()
        statements = (
            "CREATE FUNCTION shared_program_fixture.retained(integer) RETURNS integer LANGUAGE sql AS $$ SELECT $1 $$",
            "CREATE PROCEDURE shared_program_fixture.retained_procedure() LANGUAGE sql AS $$ SELECT 1 $$",
            "CREATE AGGREGATE shared_program_fixture.total(integer) (SFUNC = int4pl, STYPE = integer, INITCOND = '0')",
            "DROP AGGREGATE shared_program_fixture.total(integer); "
            "CREATE AGGREGATE shared_program_fixture.total(integer) (SFUNC = int4pl, STYPE = integer, INITCOND = '1')",
            "CREATE FUNCTION shared_program_fixture.view_write() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN RETURN NEW; END $$",
            "CREATE TRIGGER retained_write INSTEAD OF INSERT ON shared_program_fixture.retained_view "
            "FOR EACH ROW EXECUTE FUNCTION shared_program_fixture.view_write()",
            "DROP TRIGGER retained_write ON shared_program_fixture.retained_view",
            "DROP FUNCTION shared_program_fixture.retained(integer)",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                baseline = self.read()
                with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                    connection.execute(statement)
                observed = self.read()
                self.assertNotEqual(baseline["programs"], observed["programs"])

    def test_native_program_population_cannot_be_silently_truncated(self):
        self.create_shared_programs()
        with mock.patch.object(source, "MAX_PROGRAM_ROWS", 1), self.assertRaisesRegex(ValueError, "program readback"):
            self.read()

    def test_native_program_observer_does_not_execute_views_or_publish_bodies(self):
        self.create_shared_programs()
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE OR REPLACE FUNCTION shared_program_fixture.retained() RETURNS text "
                               "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'private-program-body'; END $$")
            connection.execute("CREATE ROLE program_metadata_reader")
            connection.execute("GRANT SELECT ON public.shared_fixture TO program_metadata_reader")
        self.config["database"]["username"] = "program_metadata_reader"
        try:
            observed = self.read(role="program_metadata_reader")
            self.assertEqual(observed, self.read(role="program_metadata_reader"))
            self.assertEqual(set(observed["programs"]), {"schema_version", "sha256", "entry_count"})
            for private in ("private-program-body", "shared_program_fixture", "RAISE EXCEPTION"):
                self.assertNotIn(private, json.dumps(observed))
        finally:
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute("DROP OWNED BY program_metadata_reader")
                connection.execute("DROP ROLE program_metadata_reader")

    def program_replacement_through_cleanup(self):
        self.create_shared_programs()
        return self.check_native_change_through_cleanup(
            "CREATE OR REPLACE FUNCTION shared_program_fixture.retained() RETURNS text LANGUAGE sql "
            "AS $$ SELECT 'altered-program-body'::text $$", "programs")

    def test_native_program_replacement_reaches_restarted_cleanup_observation(self):
        self.program_replacement_through_cleanup()

    def test_native_empty_schema_removal_changes_shared_snapshot(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE SCHEMA shared_catalog_empty")
        try:
            baseline = self.read()
        finally:
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute("DROP SCHEMA shared_catalog_empty")
        observed = self.read()
        self.assertEqual(baseline["relations"], observed["relations"])
        self.assertNotEqual(baseline, observed)

    def test_native_catalog_population_cannot_be_silently_truncated(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE TABLE public.shared_catalog_bounded (retained text)")
        try:
            with mock.patch.object(source, "MAX_CATALOG_ROWS", 1), self.assertRaisesRegex(ValueError, "catalog readback"):
                self.read()
        finally:
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute("DROP TABLE public.shared_catalog_bounded")

    def test_native_catalog_never_reads_unselected_table_payloads(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE ROLE catalog_metadata_reader")
            connection.execute("GRANT SELECT ON public.shared_fixture TO catalog_metadata_reader")
            connection.execute("CREATE TABLE public.shared_catalog_private (retained text)")
            connection.execute("INSERT INTO public.shared_catalog_private VALUES ('private-catalog-fixture')")
        reader = self.config["database"]["username"]
        self.config["database"]["username"] = "catalog_metadata_reader"
        try:
            observed = self.read(role="catalog_metadata_reader")
            self.assertGreater(observed["catalog"]["table_count"], observed["catalog"]["selected_table_count"])
            self.assertEqual(observed["catalog"]["selected_table_count"], 1)
            self.assertNotIn("private-catalog-fixture", json.dumps(observed))
            self.assertNotIn("shared_catalog_private", json.dumps(observed))
        finally:
            self.config["database"]["username"] = reader
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute("DROP TABLE public.shared_catalog_private")
                connection.execute("DROP OWNED BY catalog_metadata_reader")
                connection.execute("DROP ROLE catalog_metadata_reader")

    def test_native_unselected_table_replacement_reaches_restarted_cleanup_observation(self):
        self.catalog_replacement_through_cleanup()

    def catalog_replacement_through_cleanup(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE TABLE public.shared_catalog_replaced (retained text)")
        try:
            observed = self.check_native_change_through_cleanup(
                "DROP TABLE public.shared_catalog_replaced; CREATE TABLE public.shared_catalog_replaced (retained text)",
                "catalog")
            self.assertEqual(observed["table_coverage"], "selected-tables-only")
            self.assertNotIn("shared_catalog_replaced", json.dumps(observed))
            return observed
        finally:
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute("DROP TABLE public.shared_catalog_replaced")

    def test_native_sequence_reset_cannot_hide_behind_unchanged_rows_and_definitions(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigserial PRIMARY KEY")
        baseline = self.read()
        self.assertEqual(baseline["sequences"]["sequence_count"], 1)
        self.assertEqual(baseline, self.read())
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("SELECT setval('public.shared_fixture_id_seq', 1, false)")
        changed = self.read()
        self.assertEqual({key: value for key, value in baseline.items() if key != "sequences"},
                         {key: value for key, value in changed.items() if key != "sequences"})
        self.assertNotEqual(baseline["sequences"]["sha256"], changed["sequences"]["sha256"])
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            with self.assertRaises(self.psycopg.errors.UniqueViolation):
                connection.execute("INSERT INTO public.shared_fixture (tenant, value) VALUES ('three', '{}')")

    def test_native_uncalled_sequence_reset_preserves_actual_value(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigserial PRIMARY KEY")
            connection.execute("SELECT setval('public.shared_fixture_id_seq', 3, false)")
        baseline = self.read()
        self.assertEqual(baseline, self.read())
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            self.assertEqual(connection.execute(
                "SELECT last_value, is_called FROM public.shared_fixture_id_seq").fetchone(), (3, False))
            connection.execute("SELECT setval('public.shared_fixture_id_seq', 1, false)")
        changed = self.read()
        self.assertEqual({key: value for key, value in baseline.items() if key != "sequences"},
                         {key: value for key, value in changed.items() if key != "sequences"})
        self.assertNotEqual(baseline["sequences"], changed["sequences"])
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            self.assertEqual(connection.execute(
                "SELECT last_value, is_called FROM public.shared_fixture_id_seq").fetchone(), (1, False))
            with self.assertRaises(self.psycopg.errors.UniqueViolation):
                connection.execute("INSERT INTO public.shared_fixture (tenant, value) VALUES ('three', '{}')")

    def test_native_sequence_identity_default_dependency_settings_and_permissions_are_observed(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY")
        baseline = self.read()
        for statement in (
                "ALTER SEQUENCE public.shared_fixture_id_seq INCREMENT BY 2",
                "ALTER SEQUENCE public.shared_fixture_id_seq CACHE 10",
                "ALTER SEQUENCE public.shared_fixture_id_seq CYCLE",
                "GRANT USAGE ON SEQUENCE public.shared_fixture_id_seq TO PUBLIC"):
            with self.subTest(statement=statement):
                with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                    connection.execute(statement)
                changed = self.read()
                self.assertEqual(baseline["relations"], changed["relations"])
                self.assertNotEqual(baseline["sequences"], changed["sequences"])
                baseline = changed
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN other_id bigserial")
            connection.execute("ALTER SEQUENCE public.shared_fixture_other_id_seq OWNED BY NONE")
        try:
            baseline = self.read()
            self.assertEqual(baseline["sequences"]["sequence_count"], 2)
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute("SELECT setval('public.shared_fixture_other_id_seq', 50)")
            self.assertNotEqual(baseline["sequences"], self.read()["sequences"])
        finally:
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute("DROP SEQUENCE public.shared_fixture_other_id_seq CASCADE")

    def test_native_unused_sequence_is_distinct_from_called_and_requires_read_permission(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("TRUNCATE public.shared_fixture")
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigserial")
        unused = self.read()
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("SELECT setval('public.shared_fixture_id_seq', 1, true)")
        self.assertNotEqual(unused["sequences"], self.read()["sequences"])
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE ROLE sequence_observer")
            connection.execute("GRANT SELECT ON public.shared_fixture TO sequence_observer")
        self.config["database"]["username"] = "sequence_observer"
        with self.assertRaisesRegex(ValueError, "sequences are unreadable"):
            self.read(role="sequence_observer")
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("GRANT USAGE ON SEQUENCE public.shared_fixture_id_seq TO sequence_observer")
        with self.assertRaisesRegex(ValueError, "sequences are unreadable"):
            self.read(role="sequence_observer")
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("REVOKE USAGE ON SEQUENCE public.shared_fixture_id_seq FROM sequence_observer")
            connection.execute("GRANT SELECT ON SEQUENCE public.shared_fixture_id_seq TO sequence_observer")
        self.assertEqual(self.read(role="sequence_observer")["sequences"]["readable_count"], 1)

    def test_native_sequence_identifiers_are_quoted_without_mutating_state(self):
        schema = 'sequence.schema";--'
        name = 'counter.雪"\'\\;--'
        quoted = self.psycopg.sql.Identifier(schema, name)
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigserial")
            connection.execute("ALTER SEQUENCE public.shared_fixture_id_seq OWNED BY NONE")
            connection.execute(self.psycopg.sql.SQL("CREATE SCHEMA {}").format(self.psycopg.sql.Identifier(schema)))
            connection.execute(self.psycopg.sql.SQL("ALTER SEQUENCE public.shared_fixture_id_seq SET SCHEMA {}").format(
                self.psycopg.sql.Identifier(schema)))
            connection.execute(self.psycopg.sql.SQL("ALTER SEQUENCE {} RENAME TO {}").format(
                self.psycopg.sql.Identifier(schema, "shared_fixture_id_seq"), self.psycopg.sql.Identifier(name)))
        try:
            baseline = self.read()
            self.assertEqual(baseline, self.read())
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                self.assertEqual(connection.execute(self.psycopg.sql.SQL(
                    "SELECT last_value, is_called FROM {}").format(quoted)).fetchone(), (2, True))
                connection.execute("SELECT setval(%s::regclass, 50, false)", (quoted.as_string(connection),))
            self.assertNotEqual(baseline["sequences"], self.read()["sequences"])
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                self.assertEqual(connection.execute(self.psycopg.sql.SQL(
                    "SELECT last_value, is_called FROM {}").format(quoted)).fetchone(), (50, False))
        finally:
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute(self.psycopg.sql.SQL("DROP SCHEMA {} CASCADE").format(self.psycopg.sql.Identifier(schema)))

    def test_native_sequence_inventory_change_refuses_incomplete_state_reads(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigserial")
            inventory = connection.execute(source.sequence_inventory_query(self.config)).fetchone()[0]
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN other_id bigserial")
        with self.assertRaisesRegex(ValueError, "unreadable"):
            self.read(sequences=source.sequence_inventory(inventory))
        self.assertEqual(self.read()["sequences"]["sequence_count"], 2)
        with self.assertRaisesRegex(ValueError, "unreadable"):
            self.read(sequences=[])

    def test_native_sequence_bound_and_empty_inventory_cannot_hide_truncation(self):
        self.assertEqual(self.read()["sequences"]["sequence_count"], 0)
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigserial")
        with mock.patch.object(source, "MAX_SEQUENCES", 0):
            with self.assertRaisesRegex(ValueError, "bounded population"):
                self.read()

    def test_native_population_bound_refuses_truncation(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("INSERT INTO public.shared_fixture SELECT 'extra', '{}'::jsonb FROM generate_series(1,100000)")
        with self.assertRaisesRegex(ValueError, "bounded population"):
            self.read()

    def test_native_permission_change_is_not_hidden_by_unchanged_rows(self):
        baseline = self.read()
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("GRANT SELECT ON public.shared_fixture TO PUBLIC")
        changed = self.read()
        self.assertEqual(baseline["relations"], changed["relations"])
        self.assertNotEqual(baseline, changed)

    def test_native_table_behavior_changes_cannot_hide_behind_unchanged_rows_and_grants(self):
        statements = (
            "ALTER TABLE public.shared_fixture ADD CONSTRAINT tenant_required CHECK (tenant IS NOT NULL)",
            "ALTER TABLE public.shared_fixture DROP CONSTRAINT tenant_required",
            "CREATE INDEX shared_tenant_lookup ON public.shared_fixture (tenant)",
            "ALTER INDEX public.shared_tenant_lookup SET (fillfactor = 80)",
            "DROP INDEX public.shared_tenant_lookup",
            "CREATE FUNCTION public.shared_guard() RETURNS trigger LANGUAGE plpgsql AS "
            "'BEGIN RETURN NEW; END'",
            "CREATE TRIGGER shared_guard BEFORE INSERT ON public.shared_fixture "
            "FOR EACH ROW EXECUTE FUNCTION public.shared_guard()",
            "ALTER TABLE public.shared_fixture DISABLE TRIGGER shared_guard",
            "ALTER TABLE public.shared_fixture ENABLE ALWAYS TRIGGER shared_guard",
            "CREATE OR REPLACE FUNCTION public.shared_guard() RETURNS trigger LANGUAGE plpgsql AS "
            "'BEGIN RETURN NULL; END'",
            "ALTER FUNCTION public.shared_guard() SECURITY DEFINER",
            "REVOKE EXECUTE ON FUNCTION public.shared_guard() FROM PUBLIC",
            "DROP TRIGGER shared_guard ON public.shared_fixture",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                baseline = self.read()
                with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                    connection.execute(statement)
                changed = self.read()
                self.assertEqual(baseline["relations"], changed["relations"])
                self.assertEqual(baseline["authorization"], changed["authorization"])
                self.assertNotEqual(baseline, changed)
                self.assertEqual(changed, self.read())
                self.assertNotIn("RETURN NULL", json.dumps(changed))

    def test_native_authorization_covers_owners_grants_policies_and_role_membership(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE ROLE authorization_reader")
            connection.execute("CREATE ROLE authorization_group")
        statements = (
            "GRANT SELECT (tenant) ON public.shared_fixture TO authorization_reader",
            "GRANT CREATE ON SCHEMA public TO authorization_reader",
            self.psycopg.sql.SQL("GRANT CREATE ON DATABASE {} TO authorization_reader").format(
                self.psycopg.sql.Identifier(self.config["database"]["database"])),
            "ALTER TABLE public.shared_fixture OWNER TO authorization_reader",
            "ALTER TABLE public.shared_fixture ENABLE ROW LEVEL SECURITY",
            "ALTER TABLE public.shared_fixture FORCE ROW LEVEL SECURITY",
            "CREATE POLICY kept_tenant ON public.shared_fixture USING (tenant = 'one')",
            "ALTER POLICY kept_tenant ON public.shared_fixture USING (tenant = 'two')",
            "DROP POLICY kept_tenant ON public.shared_fixture",
            "GRANT authorization_group TO authorization_reader",
            "GRANT authorization_group TO authorization_reader WITH ADMIN OPTION",
            "ALTER ROLE authorization_reader BYPASSRLS",
            "ALTER ROLE authorization_reader SET search_path TO pg_catalog",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                baseline = self.read()
                with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                    connection.execute(statement)
                changed = self.read()
                self.assertEqual(baseline["relations"], changed["relations"])
                self.assertNotEqual(baseline["authorization"]["sha256"], changed["authorization"]["sha256"])
                self.assertEqual(changed, self.read())
                self.assertNotIn("authorization_reader", json.dumps(changed))

    def test_native_equivalent_grant_order_does_not_report_a_change(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE ROLE grant_first")
            connection.execute("CREATE ROLE grant_second")
            connection.execute("GRANT SELECT ON public.shared_fixture TO grant_first, grant_second")
        baseline = self.read()
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("REVOKE SELECT ON public.shared_fixture FROM grant_first, grant_second")
            connection.execute("GRANT SELECT ON public.shared_fixture TO grant_second, grant_first")
        self.assertEqual(baseline, self.read())

    def test_native_authorization_population_cannot_be_silently_truncated(self):
        with mock.patch.object(source, "MAX_AUTH_ROWS", 1):
            with self.assertRaisesRegex(ValueError, "authorization.*bounded population"):
                self.read()

    def test_native_definition_population_cannot_be_silently_truncated(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE INDEX shared_definition_bound ON public.shared_fixture (tenant)")
        with mock.patch.object(source, "MAX_DEFINITION_ROWS", 1):
            with self.assertRaisesRegex(ValueError, "definitions.*bounded population"):
                self.read()

    def test_native_definition_change_reaches_restarted_cleanup_observation(self):
        self.check_native_change_through_cleanup(
            "ALTER TABLE public.shared_fixture ADD CONSTRAINT tenant_required CHECK (tenant IS NOT NULL)",
            "definitions")

    def test_native_sequence_reset_reaches_restarted_cleanup_observation(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigserial")
        self.check_native_change_through_cleanup("SELECT setval('public.shared_fixture_id_seq', 1, false)", "sequences")

    def test_native_uncalled_sequence_reset_reaches_restarted_cleanup_observation(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigserial")
            connection.execute("SELECT setval('public.shared_fixture_id_seq', 3, false)")
        self.check_native_change_through_cleanup("SELECT setval('public.shared_fixture_id_seq', 1, false)", "sequences")

    def check_native_change_through_cleanup(self, statement, field):
        fixture = SharedCleanupTests()
        self.addCleanup(fixture.doCleanups)
        with mock.patch(__name__ + ".configuration", return_value=self.config):
            fixture.setUp()

        def execute(arguments, **options):
            self.assertEqual(arguments[0], "psql")
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                cursor = connection.execute(options["input"].decode())
                while cursor.description is None:
                    self.assertTrue(cursor.nextset())
                state = cursor.fetchone()[0]
            return subprocess.CompletedProcess(arguments, 0, json.dumps(state).encode())

        with mock.patch.object(source.collection_result_source.subprocess, "run", side_effect=execute):
            fixture.interrupted = 1
            fixture.private.lost_ack = True
            with self.assertRaisesRegex(ValueError, "response lost"):
                fixture.run_cleanup()
            baseline = fixture.record["shared_state_baseline_sha256"]
            with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                connection.execute(statement)
            fresh = IntentStore()
            fresh.objects, fresh.parent = copy.deepcopy(fixture.private.objects), fixture.private.parent
            fixture.private = fresh
            fixture.run_cleanup()
            cleanup = fixture.observed()["observations"]["cleanup"]
        self.assertEqual(fixture.record["shared_state_baseline_sha256"], baseline)
        self.assertEqual(cleanup["shared_state"]["authorization_status"], "unchanged")
        self.assertEqual(cleanup["shared_state"][field + "_status"], "changed")
        self.assertEqual(source.cleanup_outcome(cleanup), "fail")
        self.assertEqual(len(fixture.deletions), 1)
        self.assertNotIn("tenant_required", json.dumps(cleanup))
        self.assertNotIn("shared_fixture_id_seq", json.dumps(cleanup))
        return cleanup["shared_state"]

    def test_native_rule_and_relation_options_are_observed_without_data_changes(self):
        statements = (
            "CREATE RULE shared_insert_rule AS ON INSERT TO public.shared_fixture DO INSTEAD NOTHING",
            "ALTER TABLE public.shared_fixture DISABLE RULE shared_insert_rule",
            "DROP RULE shared_insert_rule ON public.shared_fixture",
            "ALTER TABLE public.shared_fixture SET (fillfactor = 80)",
            "ALTER TABLE public.shared_fixture REPLICA IDENTITY FULL",
        )
        for statement in statements:
            with self.subTest(statement=statement):
                baseline = self.read()
                with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
                    connection.execute(statement)
                changed = self.read()
                self.assertEqual(baseline["relations"], changed["relations"])
                self.assertEqual(baseline["authorization"], changed["authorization"])
                self.assertNotEqual(baseline["definitions"], changed["definitions"])
                self.assertEqual(changed, self.read())

    def test_native_foreign_key_definition_is_readable_with_its_internal_triggers(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE TABLE public.shared_parent (tenant text PRIMARY KEY)")
            connection.execute("INSERT INTO public.shared_parent VALUES ('one'), ('two')")
            connection.execute("ALTER TABLE public.shared_fixture ADD CONSTRAINT tenant_parent "
                               "FOREIGN KEY (tenant) REFERENCES public.shared_parent (tenant)")
        baseline = self.read()
        self.assertEqual(baseline, self.read())
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("ALTER TABLE public.shared_fixture DROP CONSTRAINT tenant_parent")
        changed = self.read()
        self.assertEqual(baseline["relations"], changed["relations"])
        self.assertNotEqual(baseline["definitions"], changed["definitions"])

    def test_native_authorization_readback_needs_no_credential_catalog_access(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE ROLE metadata_observer")
            connection.execute("GRANT SELECT ON public.shared_fixture TO metadata_observer")
        self.config["database"]["username"] = "metadata_observer"
        observed = self.read(role="metadata_observer")
        self.assertEqual(observed, self.read(role="metadata_observer"))
        self.assertEqual(observed["authorization"]["schema_version"], "shared-authorization/1")
        self.assertNotIn("pg_authid", source.query(self.config))
        self.assertNotIn("rolpassword", source.query(self.config))

    def test_native_row_order_and_empty_tables_are_deterministic(self):
        baseline = self.read()
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("DELETE FROM public.shared_fixture")
            connection.execute("INSERT INTO public.shared_fixture VALUES ('two', '{}'), ('one', '{\"kept\":true}')")
        self.assertEqual(self.read(), baseline)
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("DELETE FROM public.shared_fixture")
        empty = self.read()
        self.assertEqual(empty["relations"]["public.shared_fixture"]["data"]["rows"], 0)
        self.assertEqual(empty, self.read())

    def test_native_row_security_cannot_hide_another_tenants_data(self):
        with self.psycopg.connect(self.server.get_uri(), autocommit=True) as connection:
            connection.execute("CREATE ROLE shared_observer")
            connection.execute("GRANT SELECT ON public.shared_fixture TO shared_observer")
            connection.execute("ALTER TABLE public.shared_fixture ENABLE ROW LEVEL SECURITY")
            connection.execute("CREATE POLICY selected_tenant ON public.shared_fixture USING (tenant = 'one')")
        self.config["database"]["username"] = "shared_observer"
        with self.assertRaises(self.psycopg.errors.InsufficientPrivilege):
            self.read(role="shared_observer")

    def test_identifiers_cannot_supply_sql_or_unbounded_relations(self):
        for relations in (["public.shared_fixture; COMMIT"], [], ["public.shared_fixture"] * 2):
            with self.subTest(relations=relations):
                self.config["relations"] = relations
                with self.assertRaisesRegex(ValueError, "table selection"):
                    source.query(self.config)
