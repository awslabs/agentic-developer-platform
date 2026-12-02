"""Controlled sealed-campaign expiry handoff to the protected artifact finalizer."""

import base64
import copy
import datetime
import hashlib
import importlib
import io
import json
import os
import zipfile
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_s09_cleanup import CleanupFixture


class SealedStore:
    def __init__(self, snapshot, config):
        self.snapshot = snapshot
        self.config = config

    def get_object(self, *, Key, **kwargs):
        if not Key.endswith("/initial.json"):
            raise AssertionError("expiry handoff must not require a final checkpoint")
        return {"Body": io.BytesIO(self.snapshot), "ServerSideEncryption": "aws:kms",
                "SSEKMSKeyId": self.config["kms_key_id"]}


class CampaignFixture(CleanupFixture):
    def setUp(self):
        super().setUp()
        self.cleanup = importlib.import_module("campaign_cleanup")
        finalizer = mock.patch.object(self.cleanup, "finalize", self.finalize)
        finalizer.start()
        self.addCleanup(finalizer.stop)
        self.checkpoint_store = importlib.import_module("checkpoint_store")
        self.campaign_id = "selected-campaign"
        self.source_revision = "b" * 40
        self.record["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) -
                                      datetime.timedelta(seconds=30)).isoformat()
        self.launch = {"campaign_id": self.campaign_id, "revision": self.source_revision,
                       "expires_at": self.record["expires_at"]}
        self.frozen = {"sample_revision": "frozen"}
        self.limits = {"approved": True}
        self.launch["frozen_sha256"] = self.cleanup.campaign._digest(self.frozen)
        self.launch["limits_sha256"] = self.cleanup.campaign._digest(self.limits)
        self.manifest = {"campaign_id": self.campaign_id, "source_revision": self.source_revision}
        self.record["campaign"] = {"campaign_id": self.campaign_id,
                                   "source_revision": self.source_revision,
                                   "launch_sha256": hashlib.sha256(json.dumps(self.launch).encode()).hexdigest()}
        self.config = Path(self.temporary.name) / "store.json"
        self.config.write_text(json.dumps({"bucket": "private-store", "prefix": "owned",
                                           "bucket_owner": self.account,
                                           "kms_key_id": f"arn:aws:kms:us-east-1:{self.account}:key/test-key"}))
        self.config.chmod(0o600)

    def store(self):
        content = {"launch.json": self.launch, "frozen.json": self.frozen,
                   "approved-limits.json": self.limits, "manifest.json": self.manifest}
        files = {name: base64.b64encode(json.dumps(value).encode()).decode()
                 for name, value in content.items()}
        snapshot = json.dumps({"campaign_id": self.campaign_id, "revision": self.source_revision,
                               "stage": "initial", "parent_sha256": None, "files": files},
                              sort_keys=True, separators=(",", ":")).encode()
        config = json.loads(self.config.read_text())
        client = SealedStore(snapshot, config)
        return self.checkpoint_store.Store(self.config, client=client), client


class CampaignExpiryTests(CampaignFixture):
    def test_expiry_reaches_cleanup_without_final_window_or_closure_verdict(self):
        self.record["closure_state"] = "pending"
        store, _ = self.store()
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            self.cleanup.handoff(store, self.campaign_id, self.source_revision)
            self.cleanup.handoff(store, self.campaign_id, self.source_revision)
        self.assertEqual(self.record["closure_state"], "pending")
        self.assertEqual(self.record["finalization_requested"]["reason"], "expiry")
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])

    def test_failed_pilot_recovers_lost_request_and_delete_after_worker_restart(self):
        import infrastructure_source
        import shared_state_source

        self.record["closure_state"] = "fail"
        self.record["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) +
                                      datetime.timedelta(days=1)).isoformat()
        self.launch["expires_at"] = self.record["expires_at"]
        self.record["campaign"]["launch_sha256"] = hashlib.sha256(json.dumps(self.launch).encode()).hexdigest()
        store, _ = self.store()
        absent_plan = Path(self.temporary.name) / "unavailable-pilot.json"
        save = self.finalize.save

        def lost_request_ack(scope, previous, record):
            save(scope, previous, record)
            if record.get("finalization_requested") and not record.get("foreign_registry_baseline"):
                raise OSError("request acknowledgement lost")

        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_dispatch",
                                           "GITHUB_ACTOR": self.record["operator"]}), \
                mock.patch.object(self.cleanup.source_reader, "completed_pilot",
                                  side_effect=AssertionError("failed pilot was reread")):
            with mock.patch.object(self.finalize, "save", side_effect=lost_request_ack), \
                    self.assertRaisesRegex(OSError, "acknowledgement lost"):
                self.cleanup.handoff(store, self.campaign_id, self.source_revision, absent_plan,
                                     mode="manual", action="failure")
            request = copy.deepcopy(self.record["finalization_requested"])
            self.assertEqual(request["reason"], "failure")
            self.assertEqual(self.deletions, [])
            self.interrupted = 1
            with self.assertRaisesRegex(ValueError, "response lost"):
                self.cleanup.handoff(store, self.campaign_id, self.source_revision, absent_plan,
                                     mode="manual", action="probe")
            self.assertNotIn("finalization_complete", self.record)
            self.assertNotIn("receipt", self.record["artifacts"]["api"])

            restarted = CampaignFixture()
            restarted.setUp()
            self.addCleanup(restarted.doCleanups)
            restarted.record = copy.deepcopy(self.record)
            restarted.images = copy.deepcopy(self.images)
            restarted.launch = copy.deepcopy(self.launch)
            restarted.manifest = copy.deepcopy(self.manifest)
            restarted.frozen = copy.deepcopy(self.frozen)
            restarted.limits = copy.deepcopy(self.limits)
            restarted.campaign_id, restarted.source_revision = self.campaign_id, self.source_revision
            restarted_store, _ = restarted.store()
            restarted.cleanup.handoff(restarted_store, restarted.campaign_id, restarted.source_revision,
                                      absent_plan, mode="manual", action="probe")
            self.assertEqual(restarted.record["finalization_requested"], request)
            self.assertEqual(restarted.record["closure_state"], "fail")
            self.assertEqual(restarted.deletions, [])
            self.assertEqual(restarted.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
            measured = infrastructure_source.finalized_cleanup(
                restarted.revision, read=restarted.finalize.get_registered,
                inspect=restarted.artifacts.inspect_image)
            self.assertEqual(measured["owned_inventory"]["artifacts"]["api"]["state"], "absent")
            self.assertEqual(shared_state_source.cleanup_outcome(measured), "not-run")
            self.assertEqual(restarted.images["api"], {"previous-good": "sha256:" + "d" * 64})

    def test_binding_and_source_changes_refuse_before_image_effects(self):
        store, client = self.store()
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            for change, error in ((lambda: self.record["campaign"].update(campaign_id="other"), "differ"),
                                  (lambda: self.record["campaign"].update(launch_sha256="0" * 64), "differ"),
                                  (lambda: self.record.update(expires_at="2000-01-01T00:00:00Z"), "differ")):
                previous = json.loads(json.dumps(self.record))
                change()
                with self.assertRaisesRegex(ValueError, error):
                    self.cleanup.handoff(store, self.campaign_id, self.source_revision)
                self.record = previous
            client.snapshot = client.snapshot.replace(self.campaign_id.encode(), b"foreign-campaign")
            with self.assertRaisesRegex(ValueError, "checkpoint chain identity"):
                self.cleanup.handoff(store, self.campaign_id, self.source_revision)
        self.assertEqual(self.deletions, [])
        self.assertNotIn("finalization_requested", self.record)

    def test_changed_ledger_binding_during_handoff_refuses_before_delete(self):
        store, _ = self.store()
        original = self.cleanup.finalize_artifacts.registered
        calls = 0

        def changed(expected_campaign, expected_expiry):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.record["campaign"]["launch_sha256"] = "0" * 64
            return original(expected_campaign, expected_expiry)

        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}), \
             mock.patch.object(self.cleanup.finalize_artifacts, "registered", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "binding changed"):
                self.cleanup.handoff(store, self.campaign_id, self.source_revision)
        self.assertEqual(self.deletions, [])

    def test_registration_preserves_protected_campaign_binding(self):
        selected = json.loads(json.dumps(self.record))
        selected["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) +
                                  datetime.timedelta(days=1)).isoformat()
        path = Path(self.temporary.name) / "registration.json"
        path.write_text(json.dumps(selected))
        self.record = None
        self.images["api"].pop(self.revision + "-api")
        self.finalize.register(path)
        self.assertEqual(self.record["campaign"], selected["campaign"])
        self.record = None
        selected["campaign"] = None
        path.write_text(json.dumps(selected))
        with self.assertRaisesRegex(ValueError, "campaign cleanup binding"):
            self.finalize.register(path)
        self.assertIsNone(self.record)

    def test_bound_pilot_refuses_unsealed_legacy_schedule(self):
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            with self.assertRaisesRegex(ValueError, "sealed scheduled cleanup handoff"):
                self.artifacts.run("scheduled")
        self.assertEqual(self.deletions, [])
        self.assertNotIn("finalization_requested", self.record)

    def test_missing_or_malformed_campaign_binding_refuses(self):
        store, _ = self.store()
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}):
            for binding in (None, {"campaign_id": "other", "source_revision": self.source_revision,
                                   "launch_sha256": "0" * 64},
                            {"campaign_id": self.campaign_id, "source_revision": "wrong",
                             "launch_sha256": "0" * 64}):
                self.record["campaign"] = binding
                with self.assertRaises(ValueError):
                    self.cleanup.handoff(store, self.campaign_id, self.source_revision)
        self.assertEqual(self.deletions, [])
        self.assertNotIn("finalization_requested", self.record)

    def test_optional_resources_keep_pending_cleanup_intent_without_deletion(self):
        from intent_ledger import connectors

        store, _ = self.store()
        self.record["optional_resources"] = {"connectors": connectors({
            "environment": "dev", "aws_account_id": self.account, "aws_region": "us-east-1"},
            self.uri + "@" + self.digest)}
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            with self.assertRaisesRegex(ValueError, "optional resource cleanup requires"):
                self.cleanup.handoff(store, self.campaign_id, self.source_revision)
        self.assertEqual(self.record["finalization_requested"]["reason"], "expiry")
        self.assertEqual(self.deletions, [])
        self.assertNotIn("finalization_complete", self.record)

    def test_partial_config_and_manual_event_refuse_before_cleanup(self):
        store, _ = self.store()
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_dispatch"}):
            with self.assertRaisesRegex(ValueError, "mode or revision"):
                self.cleanup.handoff(store, self.campaign_id, self.source_revision)
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule",
                                      "ADP_DEVLAKE_CAMPAIGN_ID": "wrong",
                                      "ADP_DEVLAKE_CAMPAIGN_REVISION": self.source_revision}):
            with mock.patch.object(self.cleanup.checkpoint_store, "Store", return_value=store):
                with mock.patch("sys.argv", ["campaign_cleanup.py", "--config", str(self.config),
                                             "--campaign-id", self.campaign_id,
                                             "--revision", self.source_revision]):
                    with self.assertRaisesRegex(ValueError, "selection differs"):
                        self.cleanup.main()
        self.assertEqual(self.deletions, [])


class CampaignCompletionTests(CampaignFixture):
    def setUp(self):
        super().setUp()
        self.reader = importlib.import_module("source_reader")
        self.record["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) +
                                     datetime.timedelta(days=1)).isoformat()
        self.launch["expires_at"] = self.record["expires_at"]
        self.record["campaign"]["launch_sha256"] = hashlib.sha256(json.dumps(self.launch).encode()).hexdigest()
        self.plan_path = Path(__file__).resolve().parents[4] / (
            "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json")
        self.plan = json.loads(self.plan_path.read_text())
        self.manifest.update(definition_revision="c" * 40, dispatch_revision="d" * 40,
                             run_id="123", run_attempt="1", component_digests={
                                 name: "e" * 64 for name in (
                                     "gateway", "connector", "collector", "schema", "mapper", "configuration")})
        from modules.insights.tests.devlake_poc.test_s07 import provider_fixture
        from provider_evidence import selection_digest

        selection, _ = provider_fixture(self.source_revision, self.manifest["run_id"],
                                        self.manifest["run_attempt"])
        self.manifest["provider_selection"] = selection
        self.summary = {**self.manifest, "gateway_revision": self.source_revision,
                        "provider_evidence_verified": True,
                        "provider_revisions_digest": selection_digest(selection, self.source_revision),
                        "scope": "live-evidence-evaluation", "phase": "pilot", "status": "pass",
                        "independent_verification": "confirmed", "required_passed": len(
                            [row for row in self.plan["criteria"] if row["story"] != "S08"]),
                        "required_failed": 0, "required_skipped": 0, "required_not_run": 0,
                        "criteria": {row["criterion_id"]: {"outcome": "pass"}
                                     for row in self.plan["criteria"] if row["story"] != "S08"},
                        "human_interventions": 0, "unresolved_operations": [],
                        "authority_snapshot_valid": True, "requirements_snapshot_matches": True,
                        "live_profile_contract_verified": True,
                        "recovery_scenario": {"scenario_id": "SCN-02", "outcome": "pass"},
                        "unattended": {"resume_qualified": True, "repair_qualified": True}}
        self.summary.pop("campaign_id")
        self.metadata = {
            "runs/123/artifacts?per_page=100": {"total_count": 1, "artifacts": [
                {"id": 5000, "name": "devlake-pilot-123-1"}]},
            "artifacts/5000": {"id": 5000, "name": "devlake-pilot-123-1", "expired": False,
                               "workflow_run": {"id": 123, "head_sha": "d" * 40}},
            "runs/123": {"id": 123, "head_sha": "d" * 40, "run_attempt": 1,
                         "conclusion": "success", "event": "workflow_dispatch",
                         "path": ".github/workflows/devlake-poc-qualify.yml@refs/heads/main"},
            "runs/123/attempts/1/jobs?per_page=100": {"total_count": 1, "jobs": [
                {"name": "qualify", "run_id": 123, "conclusion": "success", "runner_name": "controlled"}]},
        }
        self.requests = []
        self.environment = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler",
                            "GITHUB_RUN_ID": "456", "ADP_DEVLAKE_CAMPAIGN_ID": self.campaign_id,
                            "ADP_DEVLAKE_CAMPAIGN_REVISION": self.source_revision}

    def request(self, path):
        self.requests.append(path)
        suffix = path.removeprefix("repos/aws-e/adp/actions/")
        if suffix == "artifacts/5000/zip":
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("summary.json", json.dumps(self.summary))
            return archive.getvalue()
        return json.dumps(self.metadata[suffix]).encode()

    def invoke(self):
        store, _ = self.store()
        with mock.patch.dict(os.environ, self.environment), \
             mock.patch.object(self.reader, "_github", self.request), \
             mock.patch.object(self.cleanup.checkpoint_store, "Store", return_value=store), \
             mock.patch("sys.argv", ["campaign_cleanup.py", "--config", str(self.config),
                                     "--campaign-id", self.campaign_id, "--revision", self.source_revision,
                                     "--plan", str(self.plan_path)]):
            self.cleanup.main()

    def test_qualified_pilot_requests_cleanup_before_expiry_without_closure_verdict(self):
        self.record["closure_state"] = "pending"
        self.invoke()
        self.assertEqual(self.record["finalization_requested"]["reason"], "normal_completion")
        self.assertEqual(self.record["closure_state"], "pending")
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])

    def test_pending_pilot_preserves_active_campaign(self):
        self.metadata["runs/123/artifacts?per_page=100"] = {"total_count": 0, "artifacts": []}
        self.invoke()
        self.assertNotIn("finalization_requested", self.record)
        self.assertEqual(self.deletions, [])

    def test_changed_pilot_predicates_and_pins_refuse_before_effects(self):
        original = json.loads(json.dumps(self.summary))
        for field, value in (("source_revision", "f" * 40), ("definition_revision", "f" * 40),
                             ("dispatch_revision", "f" * 40), ("run_id", "999"), ("run_attempt", "2"),
                             ("status", "fail"), ("scope", "offline-evidence-evaluation"),
                             ("provider_evidence_verified", False), ("provider_revisions_digest", "0" * 64),
                             ("authority_snapshot_valid", False), ("required_not_run", 1),
                             ("unresolved_operations", ["pending"]), ("human_interventions", 1),
                             ("unattended", {}), ("criteria", {}), ("component_digests", {})):
            with self.subTest(field=field):
                self.summary = {**original, field: value}
                with self.assertRaises(ValueError):
                    self.invoke()
                self.assertNotIn("finalization_requested", self.record)
                self.assertEqual(self.deletions, [])

    def test_changed_sealed_provider_selection_refuses_cleanup_before_effects(self):
        self.manifest["provider_selection"]["providers"]["gitlab"]["binding_revision"] += 1
        with self.assertRaisesRegex(ValueError, "provider evidence"):
            self.invoke()
        self.assertNotIn("finalization_requested", self.record)
        self.assertEqual(self.deletions, [])

    def test_foreign_expired_replayed_and_unprotected_artifacts_refuse(self):
        original = json.loads(json.dumps(self.metadata))
        changes = (
            ("artifacts/5000", "expired", True),
            ("artifacts/5000", "workflow_run", {"id": 999, "head_sha": "d" * 40}),
            ("artifacts/5000", "id", 5001),
            ("runs/123", "head_sha", "f" * 40),
            ("runs/123", "run_attempt", 2),
            ("runs/123", "conclusion", "failure"),
            ("runs/123", "event", "pull_request"),
            ("runs/123", "path", ".github/workflows/other.yml"),
            ("runs/123/attempts/1/jobs?per_page=100", "jobs", []),
            ("runs/123/artifacts?per_page=100", "total_count", 101),
            ("runs/123/artifacts?per_page=100", "artifacts", [
                {"id": 5000, "name": "devlake-pilot-123-1"}, {"id": 5001, "name": "devlake-pilot-123-1"}]),
        )
        for path, field, value in changes:
            with self.subTest(path=path, field=field):
                self.metadata = json.loads(json.dumps(original))
                self.metadata[path][field] = value
                if field == "artifacts":
                    self.metadata[path]["total_count"] = len(value)
                with self.assertRaises(ValueError):
                    self.invoke()
                self.assertNotIn("finalization_requested", self.record)
                self.assertEqual(self.deletions, [])

    def test_terminal_request_lost_ack_resumes_without_new_pilot_read_or_duplicate_delete(self):
        save = self.finalize.save

        def lose_ack(scope, previous, record):
            save(scope, previous, record)
            raise OSError("ledger response lost")

        with mock.patch.object(self.finalize, "save", lose_ack):
            with self.assertRaisesRegex(OSError, "ledger response lost"):
                self.invoke()
        request = json.loads(json.dumps(self.record["finalization_requested"]))
        self.assertEqual(request["reason"], "normal_completion")
        self.assertEqual(self.deletions, [])
        self.requests.clear()
        self.interrupted = 1
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.invoke()
        self.invoke()
        self.invoke()
        self.assertEqual(self.record["finalization_requested"], request)
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])
        self.assertEqual(self.requests, [])
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")

    def test_prior_failure_and_expiry_ignore_unavailable_pilot_and_plan(self):
        self.plan_path = Path(self.temporary.name) / "absent-plan.json"
        record = json.loads(json.dumps(self.record))
        images = json.loads(json.dumps(self.images))
        for reason in ("failure", "abort", "expiry"):
            with self.subTest(reason=reason):
                self.record = json.loads(json.dumps(record))
                self.images = json.loads(json.dumps(images))
                self.deletions.clear()
                self.record["finalization_requested"] = {
                    "reason": reason, "at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
                self.invoke()
                self.assertEqual(self.record["finalization_requested"]["reason"], reason)
                self.assertEqual(self.deletions, [("api", self.revision + "-api")])
        self.assertEqual(self.requests, [])

    def test_expiry_does_not_depend_on_pilot_readback_or_plan(self):
        self.record["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) -
                                     datetime.timedelta(seconds=30)).isoformat()
        self.launch["expires_at"] = self.record["expires_at"]
        self.record["campaign"]["launch_sha256"] = hashlib.sha256(json.dumps(self.launch).encode()).hexdigest()
        self.plan_path = Path(self.temporary.name) / "absent-plan.json"
        self.invoke()
        self.assertEqual(self.record["finalization_requested"]["reason"], "expiry")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])

    def test_optional_resources_remain_fenced_and_approved_hold_is_preserved(self):
        from intent_ledger import connectors

        self.add_worker()
        self.artifacts.run("manual", "hold", "worker")
        self.record["optional_resources"] = {"connectors": connectors({
            "environment": "dev", "aws_account_id": self.account, "aws_region": "us-east-1"},
            self.uri + "@" + self.digest)}
        with self.assertRaisesRegex(ValueError, "optional resource cleanup requires"):
            self.invoke()
        self.assertEqual(self.record["finalization_requested"]["reason"], "normal_completion")
        self.assertNotIn("finalization_complete", self.record)
        self.assertEqual(self.deletions, [])
        del self.record["optional_resources"]
        self.invoke()
        self.assertEqual(self.record["artifacts"]["worker"]["receipt"]["outcome"], "retained")
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])

    def test_manual_action_cannot_fabricate_normal_completion(self):
        with self.assertRaisesRegex(ValueError, "unsupported finalizer action"):
            self.artifacts.run("manual", "normal_completion")
        self.record["finalization_requested"] = {
            "reason": "normal_completion", "at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
        with self.assertRaisesRegex(ValueError, "lacks verified bound pilot evidence"):
            self.invoke()
        self.assertEqual(self.deletions, [])

    def test_resumed_completion_refuses_changed_sealed_manifest(self):
        self.interrupted = 1
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.invoke()
        self.manifest["run_attempt"] = "2"
        with self.assertRaisesRegex(ValueError, "differs from sealed campaign manifest"):
            self.invoke()
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])

    def test_foreign_finalizer_identity_and_manual_or_self_dependent_invocation_refuse(self):
        original = dict(self.environment)
        for field, value in (("GITHUB_EVENT_NAME", "workflow_dispatch"), ("GITHUB_RUN_ID", "123"),
                             ("GITHUB_REF", "refs/heads/other")):
            with self.subTest(field=field):
                self.environment = {**original, field: value}
                with self.assertRaises(ValueError):
                    self.invoke()
                self.assertEqual(self.deletions, [])
                self.assertNotIn("finalization_requested", self.record)
        self.environment = original
        self.role = "foreign-finalizer"
        with self.assertRaisesRegex(ValueError, "exact finalizer"):
            self.invoke()
        self.assertEqual(self.deletions, [])

    def test_concurrent_terminal_request_is_not_replaced(self):
        request = self.request
        terminal = {"reason": "abort", "at": datetime.datetime.now(datetime.timezone.utc).isoformat()}

        def abort_during_read(path):
            raw = request(path)
            if path.endswith("/zip"):
                self.record["finalization_requested"] = terminal
            return raw

        self.request = abort_during_read
        self.invoke()
        self.assertEqual(self.record["finalization_requested"], terminal)
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])

    def test_changed_ledger_binding_during_pilot_read_refuses_before_effects(self):
        request = self.request

        def change_binding(path):
            raw = request(path)
            if path.endswith("/zip"):
                self.record["campaign"]["launch_sha256"] = "0" * 64
            return raw

        self.request = change_binding
        with self.assertRaisesRegex(ValueError, "binding changed"):
            self.invoke()
        self.assertEqual(self.deletions, [])
        self.assertNotIn("finalization_requested", self.record)

    def test_missing_dispatch_pin_or_reduced_inventory_does_not_authorize_cleanup(self):
        dispatch = self.manifest.pop("dispatch_revision")
        with self.assertRaisesRegex(ValueError, "pinned independent pilot workflow revisions"):
            self.invoke()
        self.manifest["dispatch_revision"] = dispatch
        self.plan_path = Path(self.temporary.name) / "reduced-plan.json"
        self.plan_path.write_text(json.dumps({"criteria": self.plan["criteria"][:-1]}))
        with self.assertRaisesRegex(ValueError, "inventory is incomplete"):
            self.invoke()
        self.assertEqual(self.deletions, [])
        self.assertNotIn("finalization_requested", self.record)
