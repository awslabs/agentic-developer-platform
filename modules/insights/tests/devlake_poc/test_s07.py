import importlib.util
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[2] / "poc" / "devlake" / "verify_campaign.py"
SPEC = importlib.util.spec_from_file_location("verify_campaign", SOURCE)
VERIFY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFY)
LIMITS = {"controlled_updates": 20, "minimum_observation_hours": 48, "freshness_p95_minutes": 15,
          "worker_vcpu_per_job": 2, "worker_memory_mib_per_job": 4096,
          "incremental_storage_gib_per_cell": 10, "total_incremental_budget_usd": 100}


class FreshnessTests(unittest.TestCase):
    def setUp(self):
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.updates = [{"update_id": str(index), "provider": "github" if index % 2 else "jira",
                         "revision": "r1", "source_at": (start + timedelta(hours=index * 3)).isoformat()}
                        for index in range(20)]
        self.reads = [{"update_id": update["update_id"], "revision": "r1", "authorized": True,
                       "read_at": (datetime.fromisoformat(update["source_at"]) + timedelta(minutes=14)).isoformat()}
                      for update in self.updates]

    def test_nearest_rank_uses_nineteenth_of_all_twenty_updates(self):
        self.reads[-1]["read_at"] = (datetime.fromisoformat(self.updates[-1]["source_at"]) +
                                    timedelta(minutes=30)).isoformat()
        result = VERIFY.freshness(self.updates, self.reads, LIMITS)
        self.assertEqual((result["status"], result["matched"], result["p95_minutes"]), ("pass", 20, 14))
        self.reads[-2]["read_at"] = (datetime.fromisoformat(self.updates[-2]["source_at"]) +
                                    timedelta(minutes=16)).isoformat()
        self.assertEqual(VERIFY.freshness(self.updates, self.reads, LIMITS)["p95_minutes"], 16)
        self.assertEqual(VERIFY.freshness(self.updates, self.reads, LIMITS)["status"], "fail")

    def test_missing_or_stopped_source_never_shrinks_the_denominator(self):
        result = VERIFY.freshness(self.updates, self.reads[:-1], LIMITS)
        self.assertEqual((result["status"], result["matched"], result["p95_minutes"]),
                         ("incomplete", 19, None))
        self.assertEqual(result["missing"], ["19"])
        self.reads[-1]["read_at"] = None
        self.assertEqual(VERIFY.freshness(self.updates, self.reads, LIMITS)["status"], "unavailable")
        self.reads[-1]["read_at"] = (datetime.fromisoformat(self.updates[-1]["source_at"]) +
                                    timedelta(minutes=31)).isoformat()
        self.reads[-2]["read_at"] = (datetime.fromisoformat(self.updates[-2]["source_at"]) +
                                    timedelta(minutes=31)).isoformat()
        self.assertEqual(VERIFY.freshness(self.updates, self.reads, LIMITS)["status"], "fail")

    def test_authorization_revision_duplicates_and_short_soak(self):
        self.reads[-1]["authorized"] = False
        self.assertEqual(VERIFY.freshness(self.updates, self.reads, LIMITS)["status"], "unavailable")
        self.reads[-1]["authorized"] = True
        self.reads[-1]["revision"] = "old"
        self.assertEqual(VERIFY.freshness(self.updates, self.reads, LIMITS)["status"], "unavailable")
        with self.assertRaisesRegex(ValueError, "duplicated authorized read"):
            VERIFY.freshness(self.updates, self.reads + [self.reads[-1]], LIMITS)
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for index, update in enumerate(self.updates):
            update["source_at"] = (start + timedelta(hours=index * 2)).isoformat()
        self.assertEqual(VERIFY.freshness(self.updates, self.reads, LIMITS)["status"], "incomplete")

    def test_unapproved_or_unknown_cost_never_passes_bounds(self):
        observations = {"query_seconds": [2, 3, 1], "jobs": [{"vcpu": 1, "memory_mib": 1024}],
                        "storage_gib_per_cell": [1], "cost_usd": {"estimate": 2, "billed": 3,
                                                                  "basis": "itemized receipt"}}
        self.assertEqual(VERIFY.operating_bounds(observations, {"approved": False, "limits": LIMITS})["status"],
                         "unavailable")
        self.assertEqual(VERIFY.operating_bounds(observations, {"approved": True, "limits": LIMITS})["status"],
                         "pass")
        observations["cost_usd"]["billed"] = None
        self.assertEqual(VERIFY.operating_bounds(observations, {"approved": True, "limits": LIMITS})["status"],
                         "unavailable")



class CampaignTests(unittest.TestCase):
    def setUp(self):
        FreshnessTests.setUp(self)
        import sys
        import tempfile

        sys.path.insert(0, str(SOURCE.parent))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE.parent)))
        import campaign

        self.campaign = campaign
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.checkpoint = Path(self.directory.name) / "private-checkpoint.json"
        self.report = Path(self.directory.name) / "private-report.json"
        self.frozen = {"sample_revision": "pinned-v1", "updates": self.updates}
        self.approved = {"approved": True, "limits": dict(LIMITS)}
        for read in self.reads:
            read.update({"evidence_ref": "private-read-receipt", "observer": "independent reader"})
        self.first = {"batch_id": "window-1", "reads": self.reads[:10],
                      "measurements": {"query_seconds": [2, 4], "jobs": [{"vcpu": 1, "memory_mib": 1024}],
                                       "storage_gib_per_cell": [1],
                                       "cost_usd": {"estimate": 2, "billed": 3, "basis": "private billing receipt"}}}
        self.second = {"batch_id": "window-2", "reads": self.reads[10:]}

    def run_batch(self, batch):
        return self.campaign.record(self.frozen, batch, self.approved, self.checkpoint, self.report)

    def test_checkpointed_campaign_preserves_sample_and_exact_retries(self):
        import json
        import stat

        first = self.run_batch(self.first)
        self.assertEqual((first["status"], first["freshness"]["matched"]), ("incomplete", 10))
        self.assertEqual(stat.S_IMODE(self.checkpoint.stat().st_mode), 0o600)
        second = self.run_batch(self.second)
        self.assertEqual((second["status"], second["freshness"]["p95_minutes"]), ("pass", 14))
        self.assertEqual(second["bounds"]["query_seconds"]["p95"], 4)
        self.assertEqual(self.run_batch(self.second), second)
        self.assertEqual(json.loads(self.report.read_text()), second)
        self.assertEqual(stat.S_IMODE(self.report.stat().st_mode), 0o600)
        self.assertEqual(len(json.loads(self.checkpoint.read_text())["reads"]), 20)

    def test_conflicting_retry_and_changed_sample_or_limits_refuse_before_write(self):
        import copy

        self.run_batch(self.first)
        original = self.checkpoint.read_bytes()
        wrong = copy.deepcopy(self.first)
        wrong["reads"][0]["revision"] = "other"
        with self.assertRaisesRegex(ValueError, "conflicting evidence batch"):
            self.run_batch(wrong)
        self.frozen["sample_revision"] = "changed"
        with self.assertRaisesRegex(ValueError, "sample or limits changed"):
            self.run_batch(self.second)
        self.frozen["sample_revision"] = "pinned-v1"
        self.approved["limits"]["freshness_p95_minutes"] = 14
        with self.assertRaisesRegex(ValueError, "sample or limits changed"):
            self.run_batch(self.second)
        self.assertEqual(self.checkpoint.read_bytes(), original)

    def test_storage_ceiling_breach_survives_later_reduction_and_retry(self):
        import json

        self.first["measurements"]["storage_gib_per_cell"] = [11]
        self.assertEqual(self.run_batch(self.first)["bounds"]["status"], "fail")
        self.second["measurements"] = {"storage_gib_per_cell": [1]}
        result = self.run_batch(self.second)
        self.assertEqual(result["freshness"]["status"], "pass")
        self.assertEqual((result["bounds"]["status"], result["status"]), ("fail", "fail"))
        self.assertEqual(json.loads(self.checkpoint.read_text())["storage_gib_per_cell"], [11, 1])
        checkpoint = self.checkpoint.read_bytes()
        self.assertEqual(self.run_batch(self.second), result)
        self.assertEqual(self.checkpoint.read_bytes(), checkpoint)

    def test_unknown_or_overlapping_observation_does_not_corrupt_checkpoint(self):
        import copy

        unknown = copy.deepcopy(self.first)
        unknown["reads"][0]["update_id"] = "not-frozen"
        with self.assertRaisesRegex(ValueError, "read needs frozen ID"):
            self.run_batch(unknown)
        self.assertFalse(self.checkpoint.exists())
        self.run_batch(self.first)
        overlap = copy.deepcopy(self.first)
        overlap["batch_id"] = "window-2"
        with self.assertRaisesRegex(ValueError, "duplicate update across"):
            self.run_batch(overlap)
        self.assertEqual(self.run_batch(self.second)["status"], "pass")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.clients = ["writer", "exporter", "migrator", "gateway"]
        renewal = {"old_token_age_minutes": 16, "new_token_age_minutes": 1,
                   "fresh_sts": True, "verified_tls": True, "password_fallback": False}
        terminal = {"attempted_while_off": True, "owned_absent": True,
                    "foreign_and_holds_retained": True, "interrupted_resumed": True,
                    "authority_loss_escalated": True, "failed_or_not_run_preserved": True}
        b1 = {"item": "sha256:original"}
        self.observations = {
            "b1": {"native": b1, "sealed": b1, "exported": b1, "served": b1,
                   "b2_native": {"item": "sha256:edited"}, "manifest_acknowledged": True,
                   "pinned_mapper": True, "stale_generation_denied": True, "duplicate_count": 0},
            "source_outage": {"duration_minutes": 16, "checkpoint_restored": True,
                              "all_updates_reconciled": True, "duplicate_count": 0},
            "revocation": {"before_epoch": "e1", "after_epoch": "e2", "barrier_observed": True,
                           "late_pages_discarded": True, "read_denied": True, "writes_after": 0,
                           "provider_calls_after": 0},
            "db_clients": {name: dict(renewal) for name in self.clients},
            "modes": {"off": {"provider_calls": 0, "new_optional_resources": 0},
                      "connector_only": {"profile_available": True, "insights_resources": 0, "db_clients": 0},
                      "full": {"grants_checked": True, "collection_available": True},
                      "invalid_rejected": True, "disabled_during_work": True},
            "profile": {"expected_edited": "sha256:edited-profile", "after_reenable": "sha256:edited-profile",
                        "holds_before": "sha256:held", "holds_after": "sha256:held",
                        "shared_before": "sha256:shared", "shared_after": "sha256:shared"},
            "finalization": {name: {**terminal, "original_outcome": name}
                             for name in ("failed", "aborted", "expired")},
        }

    def test_missing_proof_is_unavailable_not_a_recovery_pass(self):
        self.assertEqual(VERIFY.recovery(self.observations, self.clients)["status"], "pass")
        del self.observations["revocation"]["barrier_observed"]
        result = VERIFY.recovery(self.observations, self.clients)
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["checks"]["revocation"], "unavailable")
        del self.observations["db_clients"]["exporter"]
        self.assertEqual(VERIFY.recovery(self.observations, self.clients)["checks"]["iam_renewal"], "unavailable")

    def test_restart_loss_and_revoked_late_work_fail(self):
        self.observations["source_outage"]["all_updates_reconciled"] = False
        self.observations["b1"]["exported"] = {"item": "sha256:replayed-B2"}
        self.observations["revocation"]["writes_after"] = 1
        result = VERIFY.recovery(self.observations, self.clients)
        self.assertEqual(result["status"], "fail")
        for name in ("source_outage", "sealed_b1", "revocation"):
            self.assertEqual(result["checks"][name], "fail")

    def test_stale_token_fallback_and_off_mode_finalization_fail(self):
        self.observations["db_clients"]["writer"]["password_fallback"] = True
        self.observations["modes"]["connector_only"]["db_clients"] = 1
        self.observations["profile"]["after_reenable"] = "sha256:lost-edit"
        self.observations["finalization"]["expired"]["attempted_while_off"] = False
        result = VERIFY.recovery(self.observations, self.clients)
        self.assertEqual(result["status"], "fail")
        for name in ("iam_renewal", "optional_modes", "profile_and_holds", "finalization"):
            self.assertEqual(result["checks"][name], "fail")


class RecoveryCampaignTests(unittest.TestCase):
    def setUp(self):
        CampaignTests.setUp(self)
        RecoveryTests.setUp(self)
        self.frozen["required_db_clients"] = self.clients
        self.first["recovery"] = {name: self.receipt(name) for name in ("b1", "source_outage")}
        self.second["recovery"] = {name: self.receipt(name) for name in
                                   ("revocation", "db_clients", "modes", "profile", "finalization")}

    def receipt(self, name):
        import copy

        data = copy.deepcopy(self.observations[name])
        if name == "finalization":
            for outcome, attempt in data.items():
                attempt.update({"attempt_id": outcome + "-attempt-1", "evidence_ref": "private-" + outcome})
        return {"attempt_id": name + "-attempt-1", "observer": "independent verifier",
                "evidence_ref": "private-" + name, "data": data}

    def run_batch(self, batch):
        return CampaignTests.run_batch(self, batch)

    def test_checkpointed_recovery_requires_all_categories_and_retains_attempts(self):
        import json

        initial = self.run_batch(self.first)
        self.assertEqual(initial["recovery"]["status"], "unavailable")
        self.assertEqual(initial["status"], "incomplete")
        final = self.run_batch(self.second)
        self.assertEqual(final["status"], "pass")
        self.assertEqual(final["recovery"]["status"], "pass")
        self.assertEqual(final["recovery_receipts"]["finalization"]["attempt_id"], "finalization-attempt-1")
        self.assertEqual(self.run_batch(self.second), final)
        checkpoint = json.loads(self.checkpoint.read_text())
        self.assertEqual(checkpoint["recovery"]["finalization"]["data"]["expired"]["attempt_id"],
                         "expired-attempt-1")

    def test_missing_attempt_or_conflicting_barrier_does_not_erase_receipts(self):
        import copy

        self.run_batch(self.first)
        original = self.checkpoint.read_bytes()
        changed = copy.deepcopy(self.first)
        changed["batch_id"] = "window-3"
        changed["reads"] = []
        with self.assertRaisesRegex(ValueError, "conflicting recovery case"):
            self.run_batch(changed)
        self.assertEqual(self.checkpoint.read_bytes(), original)
        self.second["recovery"]["finalization"]["data"]["expired"].pop("evidence_ref")
        with self.assertRaisesRegex(ValueError, "each finalization attempt"):
            self.run_batch(self.second)
        self.assertEqual(self.checkpoint.read_bytes(), original)

    def test_revoked_write_cannot_pass_even_when_freshness_is_healthy(self):
        self.run_batch(self.first)
        self.second["recovery"]["revocation"]["data"]["writes_after"] = 1
        final = self.run_batch(self.second)
        self.assertEqual(final["freshness"]["status"], "pass")
        self.assertEqual(final["recovery"]["checks"]["revocation"], "fail")
        self.assertEqual(final["status"], "fail")


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.pins = {"baseline_upstream": "upstream-r1", "candidate_upstream": "upstream-r2",
                     "baseline_image": "sha256:" + "1" * 64, "candidate_image": "sha256:" + "2" * 64,
                     "schema_manifest_sha256": "3" * 64, "requirements_sha256": "4" * 64,
                     "connector_contract_sha256": "5" * 64}
        rejection = {"result": "migration_required", "provider_calls": 0, "writes": 0,
                     "fallback_used": False}
        self.observations = {
            "pins": dict(self.pins),
            "patches": [{"patch_id": "extraction", "status": "reused", "resolved": True, "effort_minutes": 2},
                        {"patch_id": "adapter", "status": "conflicted", "resolved": True, "effort_minutes": 10}],
            "negative_admission": {case: dict(rejection) for case in
                                   ("missing_schema", "incompatible_schema", "missing_guard", "incompatible_connector")},
            "migrated": {"migration_role_applied": True, "receipt_sha256": self.pins["schema_manifest_sha256"],
                         "first_scope_dml": True, "new_scope_dml": True, "worker_ddl_used": False},
            "worker_ddl": {"create": "denied", "alter": "denied", "drop": "denied",
                           "schema_unchanged": True},
            "rollback": {"restored_image": self.pins["baseline_image"], "profile_before": "p",
                         "profile_after": "p", "evidence_before": "e", "evidence_after": "e",
                         "shared_before": "s", "shared_after": "s", "read_compatible": True,
                         "evidence_ref": "private-rollback-receipt"},
        }

    def test_pinned_upgrade_reports_patch_reuse_conflicts_and_effort(self):
        result = VERIFY.compatibility(self.observations, self.pins)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["patch_comparison"],
                         {"reused": 1, "rebased": 0, "conflicted": 1, "effort_minutes": 12})
        self.observations["patches"][1]["resolved"] = False
        self.assertEqual(VERIFY.compatibility(self.observations, self.pins)["checks"]["patch_comparison"], "fail")

    def test_migration_required_precedes_provider_work_and_worker_ddl_is_denied(self):
        self.observations["negative_admission"]["missing_schema"]["provider_calls"] = 1
        self.observations["negative_admission"]["incompatible_connector"]["writes"] = 1
        self.observations["worker_ddl"]["alter"] = "allowed"
        result = VERIFY.compatibility(self.observations, self.pins)
        for case in ("missing_schema", "incompatible_connector", "worker_ddl"):
            self.assertEqual(result["checks"][case], "fail")
        self.assertEqual(result["status"], "fail")

    def test_missing_schema_receipt_or_changed_restore_never_passes(self):
        self.observations["migrated"]["receipt_sha256"] = "wrong"
        self.observations["rollback"]["restored_image"] = self.pins["candidate_image"]
        result = VERIFY.compatibility(self.observations, self.pins)
        self.assertEqual(result["checks"]["migrated_dml"], "fail")
        self.assertEqual(result["checks"]["rollback"], "fail")
        del self.observations["negative_admission"]["missing_guard"]
        self.assertEqual(VERIFY.compatibility(self.observations, self.pins)["checks"]["missing_guard"],
                         "unavailable")


class CompatibilityCampaignTests(unittest.TestCase):
    def setUp(self):
        CampaignTests.setUp(self)
        CompatibilityTests.setUp(self)
        self.frozen["upgrade"] = self.pins
        self.second["upgrade"] = {"attempt_id": "upgrade-attempt-1", "observer": "independent verifier",
                                  "evidence_ref": "private-upgrade", "data": self.observations}

    def run_batch(self, batch):
        return CampaignTests.run_batch(self, batch)

    def test_pinned_upgrade_receipt_is_checkpointed_across_windows(self):
        import json

        initial = self.run_batch(self.first)
        self.assertEqual(initial["compatibility"]["status"], "unavailable")
        final = self.run_batch(self.second)
        self.assertEqual(final["status"], "pass")
        self.assertEqual(final["compatibility"]["patch_comparison"]["conflicted"], 1)
        self.assertEqual(final["upgrade_receipt"]["attempt_id"], "upgrade-attempt-1")
        self.assertEqual(self.run_batch(self.second), final)
        self.assertEqual(json.loads(self.checkpoint.read_text())["upgrade"]["attempt_id"], "upgrade-attempt-1")

    def test_changed_pin_and_conflicting_upgrade_are_refused(self):
        import copy

        self.run_batch(self.first)
        self.pins["candidate_upstream"] = "unreviewed-r3"
        with self.assertRaisesRegex(ValueError, "sample or limits changed"):
            self.run_batch(self.second)
        self.pins["candidate_upstream"] = "upstream-r2"
        self.run_batch(self.second)
        conflicting = copy.deepcopy(self.second)
        conflicting["batch_id"] = "window-3"
        conflicting["reads"] = []
        with self.assertRaisesRegex(ValueError, "conflicting upgrade receipt"):
            self.run_batch(conflicting)

    def test_missing_upgrade_cannot_pass_complete_freshness(self):
        self.run_batch(self.first)
        self.second.pop("upgrade")
        result = self.run_batch(self.second)
        self.assertEqual(result["freshness"]["status"], "pass")
        self.assertEqual((result["compatibility"]["status"], result["status"]), ("unavailable", "unavailable"))


class IsolationTests(unittest.TestCase):
    def setUp(self):
        scopes = [("a1-shared", "tenant-a", "project-1", "shared"),
                  ("a1-private", "tenant-a", "project-1", "private"),
                  ("a2-shared", "tenant-a", "project-2", "shared"),
                  ("b1-shared", "tenant-b", "project-1", "shared")]
        self.pins = {"collision_id": "same-native-id", "descriptor_sha256": "f" * 64,
                     "scopes": [{"scope_key": key, "tenant_id": tenant, "project_id": project,
                                 "realm_id": visibility + "-realm", "cell_id": key + "-cell",
                                 "source_connection_id": key + "-connection", "visibility": visibility}
                                for key, tenant, project, visibility in scopes]}
        rejection = {"result": "denied", "raw_writes": 0, "released_bytes": 0, "shared_mutations": 0}
        self.observations = {
            "routes": [{"scope_key": scope["scope_key"], "cell_id": scope["cell_id"],
                        "realm_id": scope["realm_id"], "visibility": scope["visibility"],
                        "identity": [scope["tenant_id"], scope["project_id"], scope["source_connection_id"],
                                     "issue", "same-native-id", "v1"],
                        "scope_checked_before_raw_write": True, "policy_checked_before_response": True}
                       for scope in self.pins["scopes"]],
            "concurrency": {"overlap_observed": True, "max_active_jobs": 2},
            "negative": {case: dict(rejection) for case in ("forged_route", "foreign_tenant",
                         "same_tenant_project", "private_influence", "stale_policy")},
            "policy_graph": {"descriptor_sha256": self.pins["descriptor_sha256"], "current_epoch": "epoch-2",
                             "closure_verified": True, "private_in_shared": 0, "response_rechecked": True},
            "revocation": {"before_epoch": "epoch-1", "after_epoch": "epoch-2", "barrier_observed": True,
                           "read_denied": True, "released_bytes": 0, "raw_writes_after": 0,
                           "pre_release_rechecked": True},
            "storage_denials": {name: {"workload_role": "owned-" + name, "result": "denied",
                                      "foreign_bytes": 0, "foreign_writes": 0}
                                for name in ("db", "s3", "kms")},
            "shared_publication": {"before_bytes_base64": "c2hhcmVk", "after_bytes_base64": "c2hhcmVk",
                                   "before_status": 200, "after_status": 200,
                                   "before_pointer": "v1", "after_pointer": "v1",
                                   "before_coverage": 1, "after_coverage": 1,
                                   "before_freshness": 14, "after_freshness": 14,
                                   "private_rejected": True},
        }

    def test_colliding_ids_stay_in_distinct_tenant_project_cells(self):
        result = VERIFY.isolation(self.observations, self.pins)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["checks"]["cell_and_identity_routes"], "pass")
        self.observations["routes"][2]["identity"][1] = "project-1"
        self.assertEqual(VERIFY.isolation(self.observations, self.pins)["checks"]["cell_and_identity_routes"],
                         "fail")

    def test_foreign_raw_write_revocation_and_storage_probe_fail(self):
        self.observations["negative"]["forged_route"]["raw_writes"] = 1
        self.observations["revocation"]["released_bytes"] = 4
        self.observations["storage_denials"]["s3"]["result"] = "allowed"
        result = VERIFY.isolation(self.observations, self.pins)
        for name in ("forged_route", "revocation_barrier", "s3_denial"):
            self.assertEqual(result["checks"][name], "fail")
        self.assertEqual(result["status"], "fail")

    def test_private_publication_cannot_modify_shared_bytes_or_status(self):
        self.observations["shared_publication"]["after_bytes_base64"] = "cHJpdmF0ZQ=="
        self.observations["policy_graph"]["private_in_shared"] = 1
        result = VERIFY.isolation(self.observations, self.pins)
        self.assertEqual(result["checks"]["shared_publication"], "fail")
        self.assertEqual(result["checks"]["policy_graph"], "fail")
        self.observations["shared_publication"]["after_bytes_base64"] = "not base64"
        self.assertEqual(VERIFY.isolation(self.observations, self.pins)["checks"]["shared_publication"], "fail")

    def test_missing_kms_denial_is_unavailable(self):
        del self.observations["storage_denials"]["kms"]
        result = VERIFY.isolation(self.observations, self.pins)
        self.assertEqual(result["checks"]["kms_denial"], "unavailable")
        self.assertEqual(result["status"], "unavailable")


class IsolationCampaignTests(unittest.TestCase):
    def setUp(self):
        CampaignTests.setUp(self)
        IsolationTests.setUp(self)
        self.frozen["isolation"] = self.pins
        self.second["isolation"] = {"attempt_id": "isolation-attempt-1", "observer": "independent verifier",
                                    "evidence_ref": "private-isolation", "data": self.observations}

    def run_batch(self, batch):
        return CampaignTests.run_batch(self, batch)

    def test_checkpointed_isolation_requires_proof_and_retains_receipt(self):
        import json

        self.assertEqual(self.run_batch(self.first)["isolation"]["status"], "unavailable")
        result = self.run_batch(self.second)
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["isolation_receipt"]["attempt_id"], "isolation-attempt-1")
        self.assertEqual(self.run_batch(self.second), result)
        self.assertEqual(json.loads(self.checkpoint.read_text())["isolation"]["attempt_id"],
                         "isolation-attempt-1")

    def test_missing_or_conflicting_isolation_is_not_a_pass(self):
        import copy

        self.run_batch(self.first)
        missing = copy.deepcopy(self.second)
        missing.pop("isolation")
        self.assertEqual(self.run_batch(missing)["status"], "unavailable")
        conflict = copy.deepcopy(self.second)
        conflict["batch_id"] = "window-3"
        conflict["reads"] = []
        self.run_batch(conflict)
        changed = copy.deepcopy(self.second)
        changed["batch_id"] = "window-4"
        changed["reads"] = []
        with self.assertRaisesRegex(ValueError, "conflicting isolation receipt"):
            self.run_batch(changed)


class FreshnessWindowTests(unittest.TestCase):
    def setUp(self):
        import sys

        CampaignTests.setUp(self)
        from resume_campaign import admitted, qualify, run_window

        self.admitted = admitted
        self.qualify = qualify
        self.run_window = run_window
        self.start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.root = Path(self.directory.name)
        self.pilot = self.root / "pilot-fixture"
        self.pilot.mkdir(mode=0o700)
        self.revision = "reviewed-fixture-revision"
        for index, update in enumerate(self.updates):
            source_time = self.start + timedelta(hours=48 * index / 19)
            update["source_at"] = source_time.isoformat()
            self.reads[index]["read_at"] = (source_time + timedelta(minutes=14)).isoformat()
        self.batches = []
        for window in range(12):
            lower = self.start + timedelta(hours=window * 4)
            upper = lower + timedelta(hours=4)
            reads = [read for update, read in zip(self.updates, self.reads)
                     if lower <= datetime.fromisoformat(update["source_at"]) < upper or
                     (window == 11 and datetime.fromisoformat(update["source_at"]) == upper)]
            batch = {"batch_id": f"window-{window:02}", "reads": reads}
            if window == 0:
                batch["measurements"] = self.first["measurements"]
            self.batches.append(batch)
            self.write_private(self.pilot / f"window-{window:02}.json", batch)
        self.write_private(self.pilot / "frozen.json", self.frozen)
        self.write_private(self.pilot / "approved-limits.json", self.approved)
        self.launch = {"campaign_id": "pilot-fixture", "revision": self.revision,
                       "planned_start_at": self.start.isoformat(),
                       "frozen_sha256": self.campaign._digest(self.frozen),
                       "limits_sha256": self.campaign._digest(self.approved),
                       "source_consent_ref": "private-consent", "runner_capacity_ref": "private-runner",
                       "authority_ref": "private-authority", "engine_qualification_ref": "private-engine"}
        for name in ("engine_until", "workflow_until", "authority_until", "expires_at"):
            self.launch[name] = (self.start + timedelta(hours=60)).isoformat()
        self.write_private(self.pilot / "launch.json", self.launch)

    def write_private(self, path, document):
        import json

        path.write_text(json.dumps(document))
        path.chmod(0o600)

    def run_at(self, window):
        now = self.start + timedelta(hours=(window + 1) * 4, minutes=15)
        return self.run_window(self.root, "pilot-fixture", self.revision, window, clock=lambda: now)

    def test_freshness_and_bounds(self):
        for window in range(12):
            result = self.run_at(window)
            self.assertEqual(result["batch_count"], window + 1)
        self.assertEqual(result["freshness"]["p95_minutes"], 14)
        self.assertEqual(result["freshness"]["span_hours"], 48)
        self.assertEqual(result["status"], "pass")
        now = self.start + timedelta(hours=49)
        self.assertEqual(self.qualify(self.root, "pilot-fixture", self.revision, clock=lambda: now)["windows"], 12)

    def test_out_of_order_and_short_authority_cannot_advance_window(self):
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.run_at(1)
        self.launch["engine_until"] = (self.start + timedelta(hours=55)).isoformat()
        self.write_private(self.pilot / "launch.json", self.launch)
        with self.assertRaisesRegex(ValueError, "56h"):
            self.run_at(0)
        self.assertFalse((self.pilot / "checkpoint.json").exists())

    def test_missing_update_blocks_final_readback(self):
        omitted = next(batch for batch in self.batches if batch["reads"])
        omitted["reads"].pop()
        self.write_private(self.pilot / f'{omitted["batch_id"]}.json', omitted)
        for window in range(12):
            self.run_at(window)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            now = self.start + timedelta(hours=49)
            self.qualify(self.root, "pilot-fixture", self.revision, clock=lambda: now)

    def test_missing_or_cross_window_batch_fails_closed(self):
        import copy

        (self.pilot / "window-00.json").unlink()
        now = self.start + timedelta(hours=4, minutes=21)
        with self.assertRaisesRegex(ValueError, "private campaign input"):
            self.run_window(self.root, "pilot-fixture", self.revision, 0, clock=lambda: now)
        self.assertFalse((self.pilot / "checkpoint.json").exists())
        batch = copy.deepcopy(self.batches[0])
        batch["reads"].append(self.batches[1]["reads"][0])
        self.write_private(self.pilot / "window-00.json", batch)
        with self.assertRaisesRegex(ValueError, "different frozen observation window"):
            self.run_at(0)
        self.assertFalse((self.pilot / "checkpoint.json").exists())

    def test_workflow_has_twelve_sequential_capped_jobs(self):
        import re

        workflow = (SOURCE.parents[4] / ".github/workflows/devlake-poc-qualify.yml").read_text()
        reusable = (SOURCE.parents[4] / ".github/workflows/_devlake-poc-window.yml").read_text()
        self.assertEqual(re.findall(r"^  window-(\d\d):$", workflow, re.MULTILINE),
                         [f"{index:02}" for index in range(12)])
        for index in range(1, 12):
            self.assertIn(f"    needs: [window-{index - 1:02}]", workflow)
        self.assertIn("needs: [window-11]", workflow)
        self.assertIn("timeout-minutes: 300", reusable)
        self.assertIn("environment: adp-devlake-campaign", reusable)
        self.assertIn("persist-credentials: false", reusable)
        self.assertIn("--window \"$WINDOW\"", reusable)
        self.assertIn("pip install -r modules/insights/schemas/requirements.txt", reusable)
        self.assertEqual(workflow.count("pip install -r modules/insights/schemas/requirements.txt"), 2)


class FreshnessQualificationTests(FreshnessWindowTests):
    def test_changed_admitted_pins_refuse_readback(self):
        import copy

        for window in range(12):
            self.run_at(window)
        for changed in ("sample", "limits"):
            with self.subTest(changed=changed):
                frozen = copy.deepcopy(self.frozen)
                limits = copy.deepcopy(self.approved)
                if changed == "sample":
                    frozen["sample_revision"] = "changed-sample"
                else:
                    limits["limits"]["freshness_p95_minutes"] = 1
                self.write_private(self.pilot / "frozen.json", frozen)
                self.write_private(self.pilot / "approved-limits.json", limits)
                self.launch["frozen_sha256"] = self.campaign._digest(frozen)
                self.launch["limits_sha256"] = self.campaign._digest(limits)
                self.write_private(self.pilot / "launch.json", self.launch)
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    self.qualify(self.root, "pilot-fixture", self.revision,
                                 clock=lambda: self.start + timedelta(hours=49))

    def test_stale_report_cannot_hide_checkpoint_changes(self):
        import copy
        import json

        for window in range(12):
            self.run_at(window)
        checkpoint = self.pilot / "checkpoint.json"
        original = json.loads(checkpoint.read_text())
        changed_reads = copy.deepcopy(original["reads"])
        changed_reads[0]["read_at"] = (datetime.fromisoformat(changed_reads[0]["read_at"]) -
                                      timedelta(minutes=1)).isoformat()
        for field, value in (("reads", []), ("reads", changed_reads),
                             ("storage_gib_per_cell", [11]), ("query_seconds", []),
                             ("query_seconds", [3])):
            with self.subTest(field=field, value=value):
                state = copy.deepcopy(original)
                state[field] = value
                self.write_private(checkpoint, state)
                with self.assertRaisesRegex(ValueError, "incomplete|inconsistent"):
                    self.qualify(self.root, "pilot-fixture", self.revision,
                                 clock=lambda: self.start + timedelta(hours=49))

    def test_inconsistent_report_refuses_readback(self):
        import copy
        import json

        for window in range(12):
            self.run_at(window)
        report_path = self.pilot / "report.json"
        original = json.loads(report_path.read_text())
        for changed in ("batch_count", "freshness", "bounds"):
            with self.subTest(changed=changed):
                report = copy.deepcopy(original)
                if changed == "batch_count":
                    report["batch_count"] = 11
                elif changed == "freshness":
                    report["freshness"]["p95_minutes"] = 13
                else:
                    report["bounds"]["query_seconds"]["count"] += 1
                self.write_private(report_path, report)
                with self.assertRaisesRegex(ValueError, "incomplete|inconsistent"):
                    self.qualify(self.root, "pilot-fixture", self.revision,
                                 clock=lambda: self.start + timedelta(hours=49))


class UnattendedCampaignTests(FreshnessWindowTests):
    STEPS = ("worker_restart", "workflow_loss", "queued_ci", "token_refresh",
             "checkpoint_recovery", "mediated_repair", "automatic_successor")

    def receipt(self, step):
        checkpoint_digest = self.campaign._digest(self.batches[0])
        data = {"campaign_id": "pilot-fixture", "revision": self.revision,
                "frozen_sha256": self.launch["frozen_sha256"],
                "limits_sha256": self.launch["limits_sha256"],
                "correlation_id": "correlated-operation", "operation_id": "operation-1",
                "workflow_id": "resumed-wf",
                "observed_at": (self.start + timedelta(hours=4 * (self.STEPS.index(step) + 2))).isoformat()}
        data.update({
            "worker_restart": {"lost_worker_id": "worker-1", "resumed_worker_id": "worker-2",
                               "checkpoint_batch_id": "window-00", "checkpoint_batch_sha256": checkpoint_digest},
            "workflow_loss": {"lost_workflow_id": "lost-wf", "resumed_workflow_id": "resumed-wf",
                              "checkpoint_batch_id": "window-00", "checkpoint_batch_sha256": checkpoint_digest},
            "queued_ci": {"ci_run_id": "ci-1", "queued_at": (self.start + timedelta(hours=14)).isoformat(),
                          "started_at": (self.start + timedelta(hours=15)).isoformat()},
            "token_refresh": {"old_session_id": "old-session", "new_session_id": "new-session"},
            "checkpoint_recovery": {"checkpoint_batch_id": "window-00",
                                    "checkpoint_batch_sha256": checkpoint_digest, "readback_ref": "private-readback"},
            "mediated_repair": {"failure_ref": "private-failure", "diagnosis_ref": "private-diagnosis",
                                "allowed_edit_ref": "private-edit", "repair_pr_ref": "private-pr",
                                "ci_run_id": "ci-1", "ci_pass_ref": "private-ci-pass",
                                "verified_merge_ref": "private-merge", "component_release_ref": "private-release",
                                "independent_verification_ref": "private-verification"},
            "automatic_successor": {"successor_operation_id": "successor-1",
                                    "source_operation_id": "operation-1", "trigger": "automatic",
                                    "verification_ref": "private-verification"},
        }[step])
        return {"attempt_id": step + "-attempt", "observer": "independent verifier",
                "evidence_ref": "private-" + step, "data": data}

    def add_step(self, window, step, receipt=None):
        self.batches[window]["continuation"] = {step: receipt or self.receipt(step)}
        self.write_private(self.pilot / f"window-{window:02}.json", self.batches[window])

    def test_lost_worker_and_workflow_resume_with_automatic_successor(self):
        import json

        import operating_report
        from resume_campaign import qualify_unattended

        self.run_at(0)
        for index, step in enumerate(self.STEPS, start=1):
            self.add_step(index, step)
            result = self.run_at(index)
            if index < len(self.STEPS):
                self.assertEqual(result["unattended"]["status"], "incomplete")
            else:
                self.assertEqual(result["unattended"], {"status": "pass", "missing": []})
                self.assertEqual(result["scope"], "offline-evidence-evaluation")
                self.assertEqual(self.run_at(index), result)
        now = self.start + timedelta(hours=33)
        self.assertEqual(qualify_unattended(self.root, "pilot-fixture", self.revision,
                                            clock=lambda: now)["status"], "pass")
        checkpoint = json.loads((self.pilot / "checkpoint.json").read_text())
        self.assertEqual(len(checkpoint["continuation"]), len(self.STEPS))
        self.assertEqual(checkpoint["batches"]["window-00"], self.campaign._digest(self.batches[0]))
        self.assertEqual(json.loads((self.pilot / "report.json").read_text())["continuation_receipts"]
                         ["automatic_successor"]["evidence_ref"], "private-automatic_successor")
        indexed = operating_report.build(self.root, "pilot-fixture", self.revision, clock=lambda: now)
        self.assertIn("automatic_successor-attempt", indexed["acceptance"]["AC-02"]["attempt_ids"])
        self.assertIn("private-workflow_loss", indexed["acceptance"]["AC-02"]["private_evidence_refs"])
        self.assertEqual(indexed["acceptance"]["AC-02"]["live_status"], "incomplete")

    def test_missing_or_changed_recovery_evidence_cannot_advance_checkpoint(self):
        import copy

        from resume_campaign import qualify_unattended

        self.run_at(0)
        self.add_step(1, "worker_restart")
        first = self.run_at(1)
        self.assertEqual(first["unattended"]["status"], "incomplete")
        with self.assertRaisesRegex(ValueError, "missing or inconsistent"):
            qualify_unattended(self.root, "pilot-fixture", self.revision,
                               clock=lambda: self.start + timedelta(hours=9))
        original = (self.pilot / "checkpoint.json").read_bytes()
        for step, changes, error in (
            ("workflow_loss", {"checkpoint_batch_sha256": "f" * 64}, "checkpoint"),
            ("workflow_loss", {"revision": "changed"}, "pins"),
            ("workflow_loss", {"resumed_workflow_id": "lost-wf"}, "replacement"),
            ("queued_ci", {"queued_at": (self.start + timedelta(hours=7)).isoformat(),
                           "started_at": (self.start + timedelta(hours=7)).isoformat()}, "queued CI"),
            ("token_refresh", {"new_session_id": "old-session"}, "replacement"),
            ("mediated_repair", {"ci_pass_ref": ""}, "missing observations"),
            ("workflow_loss", {"observed_at": (self.start + timedelta(hours=99)).isoformat()}, "elapsed time"),
        ):
            receipt = copy.deepcopy(self.receipt(step))
            receipt["data"]["observed_at"] = (self.start + timedelta(hours=12)).isoformat()
            receipt["data"].update(changes)
            self.add_step(2, step, receipt)
            with self.assertRaisesRegex(ValueError, error):
                self.run_at(2)
            self.assertEqual((self.pilot / "checkpoint.json").read_bytes(), original)
        self.add_step(2, "workflow_loss")
        self.run_at(2)
        self.add_step(3, "workflow_loss")
        with self.assertRaisesRegex(ValueError, "conflicting continuation step"):
            self.run_at(3)

    def test_disconnected_successor_and_tampered_report_do_not_qualify(self):
        import copy
        import json

        from resume_campaign import qualify_unattended

        self.run_at(0)
        for index, step in enumerate(self.STEPS[:-1], start=1):
            self.add_step(index, step)
            self.run_at(index)
        original = (self.pilot / "checkpoint.json").read_bytes()
        for changes in ({"verification_ref": "other"}, {"source_operation_id": "other"}, {"trigger": "manual"},
                        {"workflow_id": "lost-wf"}, {"observed_at": (self.start + timedelta(hours=9)).isoformat()}):
            receipt = copy.deepcopy(self.receipt("automatic_successor"))
            receipt["data"].update(changes)
            self.add_step(7, "automatic_successor", receipt)
            with self.assertRaisesRegex(ValueError, "disconnected"):
                self.run_at(7)
            self.assertEqual((self.pilot / "checkpoint.json").read_bytes(), original)
        self.add_step(7, "automatic_successor")
        self.run_at(7)
        report = json.loads((self.pilot / "report.json").read_text())
        report["continuation_receipts"]["workflow_loss"]["evidence_ref"] = "other"
        self.write_private(self.pilot / "report.json", report)
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            qualify_unattended(self.root, "pilot-fixture", self.revision,
                               clock=lambda: self.start + timedelta(hours=33))


class RecoveryWindowTests(FreshnessWindowTests):
    def setUp(self):
        FreshnessWindowTests.setUp(self)
        RecoveryTests.setUp(self)
        from resume_campaign import qualify_recovery

        self.qualify_recovery = qualify_recovery
        self.frozen["required_db_clients"] = self.clients
        self.write_private(self.pilot / "frozen.json", self.frozen)
        self.launch["frozen_sha256"] = self.campaign._digest(self.frozen)
        self.write_private(self.pilot / "launch.json", self.launch)
        self.batches[0]["recovery"] = {name: RecoveryCampaignTests.receipt(self, name)
                                       for name in ("b1", "source_outage")}
        self.batches[1]["recovery"] = {name: RecoveryCampaignTests.receipt(self, name)
                                       for name in ("revocation", "db_clients", "modes", "profile", "finalization")}
        for index in (0, 1):
            self.write_private(self.pilot / f"window-{index:02}.json", self.batches[index])

    def check_recovery(self):
        now = self.start + timedelta(hours=8, minutes=15)
        return self.qualify_recovery(self.root, "pilot-fixture", self.revision, clock=lambda: now)

    def test_integrated_recovery(self):
        import contextlib
        import io
        import json
        import sys
        from unittest import mock

        initial = self.run_at(0)
        self.assertEqual(initial["recovery"]["status"], "unavailable")
        with self.assertRaisesRegex(ValueError, "cases are incomplete"):
            self.check_recovery()
        final = self.run_at(1)
        self.assertEqual(final["status"], "incomplete")
        self.assertEqual(final["recovery"]["checks"]["optional_modes"], "pass")
        self.assertEqual(final["recovery"]["checks"]["finalization"], "pass")
        self.assertEqual(self.check_recovery()["batch_count"], 2)
        self.assertEqual(self.run_at(1), final)
        import resume_campaign

        output = io.StringIO()
        arguments = ["resume_campaign.py", "--root", str(self.root), "--campaign-id", "pilot-fixture",
                     "--revision", self.revision, "--recovery"]
        with mock.patch.object(sys, "argv", arguments), contextlib.redirect_stdout(output):
            resume_campaign.main(clock=lambda: self.start + timedelta(hours=8, minutes=15))
        self.assertEqual(json.loads(output.getvalue())["status"], "pass")
        self.assertEqual(json.loads(output.getvalue())["window_count"], 2)

    def test_missing_or_failed_recovery_does_not_qualify(self):
        self.run_at(0)
        del self.batches[1]["recovery"]["finalization"]
        self.write_private(self.pilot / "window-01.json", self.batches[1])
        self.run_at(1)
        with self.assertRaisesRegex(ValueError, "cases are incomplete"):
            self.check_recovery()

    def test_revoked_work_and_off_mode_failure_are_rejected(self):
        self.batches[1]["recovery"]["revocation"]["data"]["writes_after"] = 1
        self.batches[1]["recovery"]["modes"]["data"]["off"]["provider_calls"] = 1
        self.batches[1]["recovery"]["finalization"]["data"]["expired"]["attempted_while_off"] = False
        self.write_private(self.pilot / "window-01.json", self.batches[1])
        self.run_at(0)
        result = self.run_at(1)
        for name in ("revocation", "optional_modes", "finalization"):
            self.assertEqual(result["recovery"]["checks"][name], "fail")
        with self.assertRaisesRegex(ValueError, "recovery readback"):
            self.check_recovery()

    def test_changed_report_or_frozen_inventory_rejects_readback(self):
        self.run_at(0)
        self.run_at(1)
        report = self.campaign.json.loads((self.pilot / "report.json").read_text())
        report["recovery_receipts"]["modes"]["attempt_id"] = "unrelated-attempt"
        self.write_private(self.pilot / "report.json", report)
        with self.assertRaisesRegex(ValueError, "recovery readback"):
            self.check_recovery()
        self.frozen["required_db_clients"].append("new-client")
        self.write_private(self.pilot / "frozen.json", self.frozen)
        with self.assertRaisesRegex(ValueError, "launch pins"):
            self.check_recovery()


class CompatibilityWindowTests(FreshnessWindowTests):
    def setUp(self):
        FreshnessWindowTests.setUp(self)
        CompatibilityTests.setUp(self)
        from resume_campaign import qualify_compatibility

        self.qualify_compatibility = qualify_compatibility
        self.frozen["upgrade"] = self.pins
        self.write_private(self.pilot / "frozen.json", self.frozen)
        self.launch["frozen_sha256"] = self.campaign._digest(self.frozen)
        self.write_private(self.pilot / "launch.json", self.launch)
        self.batches[1]["upgrade"] = {"attempt_id": "upgrade-attempt-1", "observer": "independent verifier",
                                       "evidence_ref": "private-upgrade", "data": self.observations}
        self.write_private(self.pilot / "window-01.json", self.batches[1])

    def check_compatibility(self):
        now = self.start + timedelta(hours=8, minutes=15)
        return self.qualify_compatibility(self.root, "pilot-fixture", self.revision, clock=lambda: now)

    def test_compatibility_recovery(self):
        import contextlib
        import io
        import json
        import sys
        from unittest import mock
        import resume_campaign

        self.assertEqual(self.run_at(0)["compatibility"]["status"], "unavailable")
        with self.assertRaisesRegex(ValueError, "upgrade attempt"):
            self.check_compatibility()
        final = self.run_at(1)
        self.assertEqual(final["status"], "incomplete")
        self.assertEqual(final["compatibility"]["status"], "pass")
        self.assertEqual(final["compatibility"]["patch_comparison"]["effort_minutes"], 12)
        self.assertEqual(final["compatibility"]["checks"]["rollback"], "pass")
        self.assertEqual(self.check_compatibility()["batch_count"], 2)
        self.assertEqual(self.run_at(1), final)
        output = io.StringIO()
        arguments = ["resume_campaign.py", "--root", str(self.root), "--campaign-id", "pilot-fixture",
                     "--revision", self.revision, "--compatibility"]
        with mock.patch.object(sys, "argv", arguments), contextlib.redirect_stdout(output):
            resume_campaign.main(clock=lambda: self.start + timedelta(hours=8, minutes=15))
        self.assertEqual(json.loads(output.getvalue()),
                         {"scope": "offline-evidence-evaluation", "status": "pass", "window_count": 2})

    def test_missing_migration_receipt_never_passes(self):
        self.batches[1].pop("upgrade")
        self.write_private(self.pilot / "window-01.json", self.batches[1])
        self.run_at(0)
        self.run_at(1)
        with self.assertRaisesRegex(ValueError, "upgrade attempt"):
            self.check_compatibility()

    def test_incompatible_schema_worker_ddl_and_rollback_are_rejected(self):
        upgrade = self.batches[1]["upgrade"]["data"]
        upgrade["negative_admission"]["incompatible_schema"]["provider_calls"] = 1
        upgrade["worker_ddl"]["create"] = "allowed"
        upgrade["rollback"]["restored_image"] = self.pins["candidate_image"]
        self.write_private(self.pilot / "window-01.json", self.batches[1])
        self.run_at(0)
        result = self.run_at(1)
        for name in ("incompatible_schema", "worker_ddl", "rollback"):
            self.assertEqual(result["compatibility"]["checks"][name], "fail")
        with self.assertRaisesRegex(ValueError, "compatibility readback"):
            self.check_compatibility()

    def test_changed_pins_and_report_refuse_readback(self):
        import json

        self.run_at(0)
        self.run_at(1)
        report = json.loads((self.pilot / "report.json").read_text())
        report["upgrade_receipt"]["attempt_id"] = "other-attempt"
        self.write_private(self.pilot / "report.json", report)
        with self.assertRaisesRegex(ValueError, "compatibility readback"):
            self.check_compatibility()
        self.pins["schema_manifest_sha256"] = "6" * 64
        self.write_private(self.pilot / "frozen.json", self.frozen)
        with self.assertRaisesRegex(ValueError, "launch pins"):
            self.check_compatibility()


class IsolationWindowTests(FreshnessWindowTests):
    def setUp(self):
        FreshnessWindowTests.setUp(self)
        IsolationTests.setUp(self)
        from resume_campaign import qualify_isolation

        self.qualify_isolation = qualify_isolation
        self.frozen["isolation"] = self.pins
        self.write_private(self.pilot / "frozen.json", self.frozen)
        self.launch["frozen_sha256"] = self.campaign._digest(self.frozen)
        self.write_private(self.pilot / "launch.json", self.launch)
        self.batches[1]["isolation"] = {"attempt_id": "isolation-attempt-1", "observer": "independent verifier",
                                         "evidence_ref": "private-isolation", "data": self.observations}
        self.write_private(self.pilot / "window-01.json", self.batches[1])

    def check_isolation(self):
        now = self.start + timedelta(hours=8, minutes=15)
        return self.qualify_isolation(self.root, "pilot-fixture", self.revision, clock=lambda: now)

    def test_end_to_end_isolation(self):
        import contextlib
        import io
        import json
        import sys
        from unittest import mock
        import resume_campaign

        self.assertEqual(self.run_at(0)["isolation"]["status"], "unavailable")
        with self.assertRaisesRegex(ValueError, "isolation attempt"):
            self.check_isolation()
        result = self.run_at(1)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["isolation"]["status"], "pass")
        for name in ("cell_and_identity_routes", "revocation_barrier", "shared_publication",
                     "db_denial", "s3_denial", "kms_denial"):
            self.assertEqual(result["isolation"]["checks"][name], "pass")
        self.assertEqual(self.check_isolation()["batch_count"], 2)
        self.assertEqual(self.run_at(1), result)
        output = io.StringIO()
        arguments = ["resume_campaign.py", "--root", str(self.root), "--campaign-id", "pilot-fixture",
                     "--revision", self.revision, "--isolation"]
        with mock.patch.object(sys, "argv", arguments), contextlib.redirect_stdout(output):
            resume_campaign.main(clock=lambda: self.start + timedelta(hours=8, minutes=15))
        self.assertEqual(json.loads(output.getvalue()),
                         {"scope": "offline-evidence-evaluation", "status": "pass", "window_count": 2})

    def test_missing_storage_denial_cannot_pass(self):
        del self.batches[1]["isolation"]["data"]["storage_denials"]["kms"]
        self.write_private(self.pilot / "window-01.json", self.batches[1])
        self.run_at(0)
        result = self.run_at(1)
        self.assertEqual(result["isolation"]["checks"]["kms_denial"], "unavailable")
        with self.assertRaisesRegex(ValueError, "isolation readback"):
            self.check_isolation()

    def test_forged_route_revocation_and_private_publication_are_rejected(self):
        observed = self.batches[1]["isolation"]["data"]
        observed["routes"][2]["identity"][1] = "project-1"
        observed["negative"]["forged_route"]["raw_writes"] = 1
        observed["revocation"]["released_bytes"] = 1
        observed["shared_publication"]["after_bytes_base64"] = "cHJpdmF0ZQ=="
        self.write_private(self.pilot / "window-01.json", self.batches[1])
        self.run_at(0)
        result = self.run_at(1)
        for name in ("cell_and_identity_routes", "forged_route", "revocation_barrier", "shared_publication"):
            self.assertEqual(result["isolation"]["checks"][name], "fail")
        with self.assertRaisesRegex(ValueError, "isolation readback"):
            self.check_isolation()

    def test_changed_policy_pin_or_report_refuses_readback(self):
        import json

        self.run_at(0)
        self.run_at(1)
        report = json.loads((self.pilot / "report.json").read_text())
        report["isolation_receipt"]["attempt_id"] = "other-attempt"
        self.write_private(self.pilot / "report.json", report)
        with self.assertRaisesRegex(ValueError, "isolation readback"):
            self.check_isolation()
        self.pins["descriptor_sha256"] = "changed-policy-pin"
        self.write_private(self.pilot / "frozen.json", self.frozen)
        with self.assertRaisesRegex(ValueError, "launch pins"):
            self.check_isolation()


class CampaignSchemaTests(FreshnessWindowTests):
    def test_schema_is_valid_and_rejects_malformed_launch(self):
        from jsonschema import Draft202012Validator
        import campaign_schema

        Draft202012Validator.check_schema(campaign_schema.SCHEMA)
        campaign_schema.validate(self.launch, "launch")
        campaign_schema.validate(self.frozen, "frozen")
        campaign_schema.validate(self.approved, "limits")
        campaign_schema.validate(self.batches[0], "batch")
        self.launch.pop("engine_until")
        self.write_private(self.pilot / "launch.json", self.launch)
        with self.assertRaisesRegex(ValueError, "launch does not match campaign schema"):
            self.run_at(0)
        self.assertFalse((self.pilot / "checkpoint.json").exists())

    def test_malformed_frozen_sample_and_limits_reject_before_checkpoint(self):
        removed = self.frozen["updates"].pop()
        self.write_private(self.pilot / "frozen.json", self.frozen)
        self.launch["frozen_sha256"] = self.campaign._digest(self.frozen)
        self.write_private(self.pilot / "launch.json", self.launch)
        with self.assertRaisesRegex(ValueError, "frozen does not match campaign schema"):
            self.run_at(0)
        self.frozen["updates"].append(removed)
        self.write_private(self.pilot / "frozen.json", self.frozen)
        self.launch["frozen_sha256"] = self.campaign._digest(self.frozen)
        self.approved["limits"]["freshness_p95_minutes"] = 16
        self.write_private(self.pilot / "approved-limits.json", self.approved)
        self.launch["limits_sha256"] = self.campaign._digest(self.approved)
        self.write_private(self.pilot / "launch.json", self.launch)
        with self.assertRaisesRegex(ValueError, "limits does not match campaign schema"):
            self.run_at(0)
        self.assertFalse((self.pilot / "checkpoint.json").exists())

    def test_malformed_batch_and_direct_campaign_reject_before_write(self):
        bad_batch = self.batches[0]
        original = bad_batch["reads"][0]["read_at"]
        bad_batch["reads"][0]["read_at"] = "private-malformed-value"
        self.write_private(self.pilot / "window-00.json", bad_batch)
        with self.assertRaisesRegex(ValueError, "batch does not match campaign schema") as failure:
            self.run_at(0)
        self.assertNotIn("private-malformed-value", str(failure.exception))
        self.assertFalse((self.pilot / "checkpoint.json").exists())
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            bad_batch["reads"][0]["read_at"] = original
            bad_batch["measurements"]["query_seconds"] = ["invalid"]
            with self.assertRaisesRegex(ValueError, "batch does not match campaign schema"):
                self.campaign.record(self.frozen, bad_batch, self.approved,
                                     Path(directory) / "checkpoint.json", Path(directory) / "report.json")
            self.assertFalse((Path(directory) / "checkpoint.json").exists())

    def test_invalid_checkpoint_and_report_reject_readback(self):
        import json

        self.run_at(0)
        state = json.loads((self.pilot / "checkpoint.json").read_text())
        state["batches"]["window-00"] = "invalid-digest"
        self.write_private(self.pilot / "checkpoint.json", state)
        with self.assertRaisesRegex(ValueError, "checkpoint does not match campaign schema"):
            self.run_at(1)
        self.assertNotIn("window-01", json.loads((self.pilot / "checkpoint.json").read_text())["batches"])
        state["batches"]["window-00"] = self.campaign._digest(self.batches[0])
        self.write_private(self.pilot / "checkpoint.json", state)
        for window in range(1, 12):
            self.run_at(window)
        report = json.loads((self.pilot / "report.json").read_text())
        del report["status"]
        self.write_private(self.pilot / "report.json", report)
        with self.assertRaisesRegex(ValueError, "report does not match campaign schema"):
            self.qualify(self.root, "pilot-fixture", self.revision,
                         clock=lambda: self.start + timedelta(hours=49))

    def test_older_checkpoint_remains_resumable_without_new_case_fields(self):
        import json

        self.run_at(0)
        checkpoint = self.pilot / "checkpoint.json"
        state = json.loads(checkpoint.read_text())
        for field in ("recovery", "upgrade", "isolation", "continuation"):
            state.pop(field)
        self.write_private(checkpoint, state)
        result = self.run_at(1)
        self.assertEqual(result["batch_count"], 2)
        restored = json.loads(checkpoint.read_text())
        self.assertEqual(restored["recovery"], {})
        self.assertIsNone(restored["upgrade"])
        self.assertIsNone(restored["isolation"])


class OperatingReportTests(FreshnessWindowTests):
    def setUp(self):
        FreshnessWindowTests.setUp(self)
        RecoveryTests.setUp(self)
        self.frozen["required_db_clients"] = self.clients
        self.batches[0]["recovery"] = {name: RecoveryCampaignTests.receipt(self, name)
                                       for name in ("b1", "source_outage")}
        self.batches[1]["recovery"] = {name: RecoveryCampaignTests.receipt(self, name)
                                       for name in ("revocation", "db_clients", "modes", "profile", "finalization")}
        CompatibilityTests.setUp(self)
        self.frozen["upgrade"] = self.pins
        self.batches[1]["upgrade"] = {"attempt_id": "upgrade-attempt-1", "observer": "independent verifier",
                                       "evidence_ref": "private-upgrade", "data": self.observations}
        IsolationTests.setUp(self)
        self.frozen["isolation"] = self.pins
        self.batches[1]["isolation"] = {"attempt_id": "isolation-attempt-1", "observer": "independent verifier",
                                         "evidence_ref": "private-isolation", "data": self.observations}
        self.write_private(self.pilot / "frozen.json", self.frozen)
        self.launch["frozen_sha256"] = self.campaign._digest(self.frozen)
        self.write_private(self.pilot / "launch.json", self.launch)
        for window in (0, 1):
            self.write_private(self.pilot / f"window-{window:02}.json", self.batches[window])

    def report_index(self, hours=9):
        import operating_report

        return operating_report.build(self.root, "pilot-fixture", self.revision,
                                      clock=lambda: self.start + timedelta(hours=hours))

    def test_all_criteria_indexed_with_private_attempts_and_missing_live_proof(self):
        import json
        import stat

        self.run_at(0)
        self.run_at(1)
        result = self.report_index()
        self.assertEqual(result["verdict"], "incomplete")
        self.assertEqual(set(result["acceptance"]), {"AC-01", "AC-02", "AC-03", "AC-04"})
        self.assertEqual([result["acceptance"][key]["offline_status"] for key in sorted(result["acceptance"])],
                         ["incomplete", "pass", "pass", "pass"])
        for criterion, row in result["acceptance"].items():
            self.assertEqual(row["revision"], self.revision)
            self.assertEqual(row["run_id"], "pilot-fixture")
            self.assertEqual(row["scenario"], "SCN-" + criterion[-2:])
            self.assertTrue(row["attempt_ids"])
            self.assertTrue(row["private_evidence_refs"])
            self.assertEqual((row["live_status"], row["cleanup_status"]), ("incomplete", "unverified"))
            self.assertTrue(row["missing_live_proof"])
        self.assertIn("expired-attempt-1", result["acceptance"]["AC-02"]["attempt_ids"])
        self.assertIn("private-upgrade", result["acceptance"]["AC-03"]["private_evidence_refs"])
        output = self.pilot / "operating-report.json"
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
        self.assertEqual(json.loads(output.read_text()), result)
        self.assertEqual(self.report_index(), result)

    def test_complete_offline_soak_or_expiry_does_not_promote_live_acceptance(self):
        import contextlib
        import io
        import json
        import sys
        from unittest import mock
        import operating_report

        for window in range(12):
            self.run_at(window)
        result = self.report_index(hours=70)
        self.assertEqual(result["acceptance"]["AC-01"]["offline_status"], "pass")
        self.assertTrue(all(item["live_status"] == "incomplete" for item in result["acceptance"].values()))
        self.assertEqual(result["measurements"]["freshness"]["p95_minutes"], 14)
        output = io.StringIO()
        args = ["operating_report.py", "--root", str(self.root), "--campaign-id", "pilot-fixture",
                "--revision", self.revision]
        with mock.patch.object(sys, "argv", args), contextlib.redirect_stdout(output):
            operating_report.main()
        self.assertEqual(json.loads(output.getvalue())["verdict"], "incomplete")
        self.assertNotIn("private-upgrade", output.getvalue())

    def test_absent_receipts_and_tampering_cannot_fabricate_acceptance(self):
        import json

        for key in ("recovery", "upgrade", "isolation"):
            self.batches[1].pop(key)
        self.write_private(self.pilot / "window-01.json", self.batches[1])
        self.run_at(0)
        self.run_at(1)
        result = self.report_index()
        for criterion in ("AC-03", "AC-04"):
            self.assertEqual(result["acceptance"][criterion]["offline_status"], "unavailable")
            self.assertEqual(result["acceptance"][criterion]["attempt_ids"], [])
        self.assertEqual(result["acceptance"]["AC-02"]["offline_status"], "unavailable")
        output = self.pilot / "operating-report.json"
        original = output.read_bytes()
        report = json.loads((self.pilot / "report.json").read_text())
        report["status"] = "pass"
        self.write_private(self.pilot / "report.json", report)
        with self.assertRaisesRegex(ValueError, "verdict differs"):
            self.report_index()
        self.assertEqual(output.read_bytes(), original)
        report["status"] = "fail"
        self.write_private(self.pilot / "report.json", report)
        state = json.loads((self.pilot / "checkpoint.json").read_text())
        state["recovery"]["b1"]["data"]["duplicate_count"] = 1
        self.write_private(self.pilot / "checkpoint.json", state)
        with self.assertRaisesRegex(ValueError, "evidence differs"):
            self.report_index()
        self.assertEqual(output.read_bytes(), original)


class ProtectedVerdictHost:
    def __init__(self):
        self.bindings = [{"repository": "example/insights", "issue_number": number,
                          "requirement_revision": revision * 64}
                         for number, revision in ((11, "a"), (12, "b"))]
        self.verdict = {"run_id": "accepted-run", "run_attempt": 1, "phase": "closure", "status": "accepted",
                        "receipt_ref": "protected-final-receipt", "requirements": self.bindings,
                        "acceptance": {f"{kind}-{index:02}": "pass" for kind in ("AC", "SCN")
                                       for index in range(1, 5)}}
        self.issues = {item["issue_number"]: {**item, "state": "open", "closure_key": None}
                       for item in self.bindings}
        self.closes = []
        self.lose_ack = False
        self.race = False
        self.stop_on_number = None

    def read_final_verdict(self, run_id):
        return self.verdict

    def read_accepted_issues(self, run_id):
        return self.bindings

    def read_issue(self, repository, number):
        return dict(self.issues[number])

    def close_issue_if_current(self, repository, number, revision, closure_key):
        if number == self.stop_on_number:
            raise ConnectionError("closure unavailable before write")
        issue = self.issues[number]
        if self.race:
            issue["requirement_revision"] = "c" * 64
        if issue["state"] != "open" or issue["requirement_revision"] != revision:
            raise ValueError("atomic compare-and-close refused a changed revision")
        issue.update(state="closed", closure_key=closure_key)
        self.closes.append(number)
        if self.lose_ack:
            self.lose_ack = False
            raise ConnectionError("closure response lost after write")


class CompletionConsumerTests(unittest.TestCase):
    def setUp(self):
        specification = importlib.util.spec_from_file_location("complete_campaign", SOURCE.with_name("complete_campaign.py"))
        complete_campaign = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(complete_campaign)

        self.consume = complete_campaign.consume
        self.host = ProtectedVerdictHost()

    def test_protected_verdict_closes_once_and_lost_ack_reconciles(self):
        self.host.lose_ack = True
        first = self.consume("accepted-run", self.host)
        self.assertEqual([item["issue_number"] for item in first["closed"]], [11, 12])
        self.assertEqual(self.host.closes, [11, 12])
        retry = self.consume("accepted-run", self.host)
        self.assertEqual(retry["closed"], [])
        self.assertEqual([item["issue_number"] for item in retry["replayed"]], [11, 12])
        self.assertEqual(self.host.closes, [11, 12])

    def test_changed_current_revision_refuses_every_issue_before_closure(self):
        self.host.issues[12]["requirement_revision"] = "c" * 64
        with self.assertRaisesRegex(ValueError, "requirement revision changed"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [])
        self.assertEqual(self.host.issues[11]["state"], "open")

    def test_changed_accepted_revision_or_missing_verdict_never_closes(self):
        self.host.verdict["requirements"] = [{**self.host.bindings[0], "requirement_revision": "c" * 64},
                                             self.host.bindings[1]]
        with self.assertRaisesRegex(ValueError, "revisions differ"):
            self.consume("accepted-run", self.host)
        self.host.verdict["requirements"] = self.host.bindings
        self.host.verdict["acceptance"]["AC-02"] = "not_run"
        with self.assertRaisesRegex(ValueError, "not eligible"):
            self.consume("accepted-run", self.host)
        self.host.verdict["acceptance"]["AC-02"] = "pass"
        self.host.verdict["phase"] = "pilot"
        with self.assertRaisesRegex(ValueError, "not eligible"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [])

    def test_atomic_revision_race_refuses_close_and_unrelated_close_cannot_replay(self):
        self.host.race = True
        with self.assertRaisesRegex(ValueError, "requirement revision changed"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [])
        self.host.race = False
        self.host.issues[11]["requirement_revision"] = "a" * 64
        self.host.issues[11].update(state="closed", closure_key="unrelated")
        with self.assertRaisesRegex(ValueError, "without this protected verdict"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [])

    def test_unknown_state_prevents_closure_and_new_receipt_is_distinct(self):
        self.host.issues[12]["state"] = "unknown"
        with self.assertRaisesRegex(ValueError, "state is unavailable"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [])
        self.host.issues[12]["state"] = "open"
        self.consume("accepted-run", self.host)
        self.host.verdict["run_attempt"] = 2
        with self.assertRaisesRegex(ValueError, "without this protected verdict"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [11, 12])

    def test_partial_close_retries_without_reclosing_first_issue(self):
        self.host.stop_on_number = 12
        with self.assertRaisesRegex(ConnectionError, "before write"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [11])
        self.assertEqual(self.host.issues[12]["state"], "open")
        self.host.stop_on_number = None
        retry = self.consume("accepted-run", self.host)
        self.assertEqual([item["issue_number"] for item in retry["closed"]], [12])
        self.assertEqual([item["issue_number"] for item in retry["replayed"]], [11])
        self.assertEqual(self.host.closes, [11, 12])


if __name__ == "__main__":
    unittest.main()
