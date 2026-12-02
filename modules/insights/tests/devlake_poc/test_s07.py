import hashlib
import importlib.util
import re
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


import json
import subprocess
import sys
import tempfile

class PilotCLITests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.manifest = Path(self.directory.name) / "manifest.json"
        self.plan = Path(__file__).resolve().parents[4] / "docs" / "engineering-insights" / "devlake-poc" / "delivery-flow" / "acceptance-mapping.json"

    def run_cli(self, phase="pilot"):
        return subprocess.run([sys.executable, str(SOURCE), "--phase", phase,
                               "--manifest", str(self.manifest), "--plan", str(self.plan)],
                              capture_output=True, text=True, check=False)

    def test_absent_and_malformed_manifest_fail_without_summary(self):
        for content in (None, "{invalid"):
            if content is not None:
                self.manifest.write_text(content)
            result = self.run_cli()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("manifest is missing or invalid JSON", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_unknown_phase_fails(self):
        self.manifest.write_text("{}")
        result = self.run_cli("unrecognized")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid choice", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_missing_criteria_fail_without_passing_summary(self):
        self.manifest.write_text(json.dumps({"criteria": {}}))
        result = self.run_cli()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("46 required criteria", result.stderr)
        self.assertNotIn("PASS", result.stdout + result.stderr)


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

    def test_query_distribution_survives_incomplete_and_failed_operating_bounds(self):
        observations = {"query_seconds": list(range(20, 0, -1))}
        for storage, expected in (([], "unavailable"), ([11], "fail")):
            observations["storage_gib_per_cell"] = storage
            with self.subTest(status=expected):
                result = VERIFY.operating_bounds(observations, {"approved": True, "limits": LIMITS})
                self.assertEqual(result["status"], expected)
                self.assertEqual(result["query_seconds"], {"count": 20, "p95": 19, "max": 20})
                self.assertIsNone(result["cost_usd"])
        self.assertEqual(observations["query_seconds"], list(range(20, 0, -1)))

    def test_absent_query_samples_stay_unavailable_in_partial_bounds(self):
        for queries in (None, []):
            with self.subTest(queries=queries):
                result = VERIFY.operating_bounds({"query_seconds": queries}, {"approved": True, "limits": LIMITS})
                self.assertEqual(result["status"], "unavailable")
                self.assertIsNone(result["query_seconds"])

    def test_known_limit_failures_are_not_hidden_by_missing_measurements(self):
        cases = (
            {"jobs": [{"vcpu": 3, "memory_mib": 512}]},
            {"jobs": [{"vcpu": 1, "memory_mib": 4097}]},
            {"storage_gib_per_cell": [11]},
            {"cost_usd": {"estimate": 101, "billed": None, "basis": "accepted forecast"}},
            {"cost_usd": {"estimate": None, "billed": 101, "basis": "attributable bill"}},
        )
        for observations in cases:
            with self.subTest(observations=observations):
                result = VERIFY.operating_bounds(observations, {"approved": True, "limits": LIMITS})
                self.assertEqual(result["status"], "fail")
                self.assertIsNone(result["query_seconds"])
                self.assertEqual(VERIFY.operating_bounds(
                    observations, {"approved": False, "limits": LIMITS})["status"], "unavailable")

    def test_actual_billing_lower_bound_preserves_precision_without_earning_a_pass(self):
        cost = {"estimate": None, "billed": None, "basis": "independent whole-day billing",
                "billed_lower_bound_usd": "100.000000000000001"}
        self.assertEqual(VERIFY.operating_bounds(
            {"cost_usd": cost}, {"approved": True, "limits": LIMITS})["status"], "fail")
        cost["billed_lower_bound_usd"] = "100"
        self.assertEqual(VERIFY.operating_bounds(
            {"cost_usd": cost}, {"approved": True, "limits": LIMITS})["status"], "unavailable")
        for invalid in (True, 100, "NaN", "Infinity", "-1", "1e-1000000", "0" * 65):
            cost["billed_lower_bound_usd"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                VERIFY.operating_bounds({"cost_usd": cost}, {"approved": True, "limits": LIMITS})
        cost.update(billed=1, billed_lower_bound_usd="2")
        with self.assertRaisesRegex(ValueError, "below independently observed"):
            VERIFY.operating_bounds({"cost_usd": cost}, {"approved": True, "limits": LIMITS})

    def test_partial_measurements_at_the_ceiling_never_earn_a_pass(self):
        cases = (
            {},
            {"query_seconds": [1]},
            {"jobs": [{"vcpu": 2, "memory_mib": 4096}]},
            {"storage_gib_per_cell": [10]},
            {"cost_usd": {"estimate": 100, "billed": None, "basis": "accepted forecast"}},
            {"cost_usd": {"estimate": None, "billed": 100, "basis": "attributable bill"}},
            {"cost_usd": {"estimate": 101, "billed": 101, "basis": ""}},
        )
        for observations in cases:
            with self.subTest(observations=observations):
                self.assertEqual(VERIFY.operating_bounds(
                    observations, {"approved": True, "limits": LIMITS})["status"], "unavailable")

    def test_invalid_partial_measurements_are_not_hidden_by_missing_sources(self):
        for value in (float("nan"), float("inf"), -1, True, "11"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "finite and nonnegative"):
                VERIFY.operating_bounds({"storage_gib_per_cell": [value]}, {"approved": True, "limits": LIMITS})

    def test_measured_memory_peak_does_not_supply_an_unknown_cpu_peak(self):
        observations = {"query_seconds": [1], "jobs": [{"vcpu": None, "memory_mib": 4096}],
                        "storage_gib_per_cell": [1],
                        "cost_usd": {"estimate": 2, "billed": 3, "basis": "controlled billing receipt"}}
        self.assertEqual(VERIFY.operating_bounds(
            observations, {"approved": True, "limits": LIMITS})["status"], "unavailable")
        observations["jobs"].append({"vcpu": 1, "memory_mib": 1024})
        self.assertEqual(VERIFY.operating_bounds(
            observations, {"approved": True, "limits": LIMITS})["status"], "unavailable")
        observations["jobs"][0]["memory_mib"] = 4097
        self.assertEqual(VERIFY.operating_bounds(
            observations, {"approved": True, "limits": LIMITS})["status"], "fail")

    def test_cpu_lower_bound_proves_breaches_but_cannot_prove_a_peak_pass(self):
        observations = {"query_seconds": [1], "jobs": [{"vcpu": None, "memory_mib": 512}],
                        "storage_gib_per_cell": [1],
                        "cost_usd": {"estimate": 2, "billed": 3, "basis": "controlled billing receipt"}}
        for bound, expected in ((0, "unavailable"), (2, "unavailable"), (3, "fail")):
            with self.subTest(lower_bound=bound):
                observations["jobs"][0]["vcpu_lower_bound"] = bound
                self.assertEqual(VERIFY.operating_bounds(
                    observations, {"approved": True, "limits": LIMITS})["status"], expected)
                self.assertEqual(VERIFY.operating_bounds(
                    observations, {"approved": False, "limits": LIMITS})["status"], "unavailable")

    def test_cpu_lower_bound_must_be_valid_and_consistent_with_a_known_peak(self):
        job = {"vcpu": None, "memory_mib": 512}
        for value in (float("nan"), float("inf"), -1, True, "3", None):
            job["vcpu_lower_bound"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "finite and nonnegative"):
                VERIFY.operating_bounds({"jobs": [job]}, {"approved": True, "limits": LIMITS})
        job.update(vcpu=1, vcpu_lower_bound=2)
        with self.assertRaisesRegex(ValueError, "below.*lower bound"):
            VERIFY.operating_bounds({"jobs": [job]}, {"approved": True, "limits": LIMITS})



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

    def test_partial_storage_failure_survives_checkpoint_replay_and_later_reduction(self):
        self.first["measurements"] = {"storage_gib_per_cell": [11]}
        first = self.run_batch(self.first)
        self.assertEqual((first["bounds"]["status"], first["status"]), ("fail", "fail"))
        self.assertEqual(self.run_batch(self.first), first)
        self.second["measurements"] = {"storage_gib_per_cell": [1]}
        result = self.run_batch(self.second)
        self.assertEqual((result["bounds"]["status"], result["status"]), ("fail", "fail"))
        state = json.loads(self.checkpoint.read_text())
        self.assertEqual(state["storage_gib_per_cell"], [11, 1])
        self.assertEqual(state["jobs"], [])
        self.assertIsNone(state["cost_usd"])
        self.assertEqual(self.run_batch(self.second), result)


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
        identity = self.observations["routes"][2]["identity"]
        for index, changed in ((0, "tenant-b"), (1, "project-1"), (2, "foreign-connection")):
            original = identity[index]
            identity[index] = changed
            with self.subTest(index=index):
                refused = VERIFY.isolation(self.observations, self.pins)
                self.assertEqual(refused["checks"]["cell_and_identity_routes"], "fail")
                self.assertEqual(refused["status"], "fail")
            identity[index] = original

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

    def test_interrupted_report_write_resumes_exact_original_checkpoint(self):
        import json

        first = self.run_at(0)
        checkpoint = self.pilot / "checkpoint.json"
        report = self.pilot / "report.json"
        original = checkpoint.read_bytes()
        report.unlink()
        retry_at = self.start + timedelta(hours=4, minutes=30)
        self.assertEqual(self.run_window(self.root, "pilot-fixture", self.revision, 0,
                                         clock=lambda: retry_at), first)
        self.assertEqual(checkpoint.read_bytes(), original)
        self.assertEqual(json.loads(report.read_text()), first)
        self.assertEqual(self.run_at(1)["batch_count"], 2)
        self.assertEqual(json.loads(checkpoint.read_text())["reads"][:len(self.batches[0]["reads"])],
                         self.batches[0]["reads"])

    def test_late_first_observation_cannot_be_backfilled_as_on_time(self):
        late = self.start + timedelta(hours=4, minutes=21)
        with self.assertRaisesRegex(ValueError, "missed the approved checkpoint window"):
            self.run_window(self.root, "pilot-fixture", self.revision, 0, clock=lambda: late)
        self.assertFalse((self.pilot / "checkpoint.json").exists())

    def test_resume_refuses_missing_or_modified_original_batch(self):
        import copy
        import json

        self.run_at(0)
        checkpoint = self.pilot / "checkpoint.json"
        original = checkpoint.read_bytes()
        batch_path = self.pilot / "window-00.json"
        batch_path.unlink()
        with self.assertRaisesRegex(ValueError, "private campaign input"):
            self.run_at(1)
        self.write_private(batch_path, self.batches[0])
        changed = copy.deepcopy(self.batches[0])
        changed["reads"][0]["evidence_ref"] = "different-source"
        self.write_private(batch_path, changed)
        with self.assertRaisesRegex(ValueError, "inconsistent with original observation"):
            self.run_at(1)
        self.write_private(batch_path, self.batches[0])
        state = json.loads(original)
        state["reads"][0]["evidence_ref"] = "different-source"
        self.write_private(checkpoint, state)
        with self.assertRaisesRegex(ValueError, "evidence differs"):
            self.run_at(1)
        self.assertEqual(json.loads(checkpoint.read_text()), state)
        self.assertNotIn("window-01", json.loads(checkpoint.read_text())["batches"])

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
        for job in ("contracts", "billing-reconciliation", "qualify"):
            steps = re.split(r"\n  [a-z][a-z0-9-]*:\n", workflow.split(f"  {job}:\n", 1)[1], maxsplit=1)[0]
            self.assertIn("pip install -r modules/insights/schemas/requirements.txt", steps)
        self.assertLess(workflow.index("checkpoint_store.py restore-final"),
                        workflow.index("modules/insights/poc/devlake/operating_report.py"))
        self.assertLess(workflow.index("modules/insights/poc/devlake/operating_report.py"),
                        workflow.index("verify_campaign.py "))
        self.assertLess(workflow.index("modules/insights/poc/devlake/operating_report.py"),
                        workflow.index("checkpoint_store.py publish-final-index"))
        self.assertLess(workflow.index("checkpoint_store.py publish-final-index"),
                        workflow.index("verify_campaign.py "))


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

    def test_missing_source_blocks_qualification_without_masking_failed_finalization(self):
        import json

        self.run_at(0)
        checkpoint = self.pilot / "checkpoint.json"
        preserved = checkpoint.read_bytes()
        (self.pilot / "window-01.json").unlink()
        with self.assertRaisesRegex(ValueError, "private campaign input"):
            self.run_window(self.root, "pilot-fixture", self.revision, 1,
                            clock=lambda: self.start + timedelta(hours=8, minutes=21))
        self.assertEqual(checkpoint.read_bytes(), preserved)
        with self.assertRaisesRegex(ValueError, "cases are incomplete"):
            self.check_recovery()
        with self.assertRaisesRegex(ValueError, "required windows"):
            self.qualify(self.root, "pilot-fixture", self.revision,
                         clock=lambda: self.start + timedelta(hours=49))
        finalizer_workflow = (SOURCE.parents[4] / ".github/workflows/insights-poc-finalize.yml").read_text()
        self.assertIn("options: [probe, abort, failure, hold]", finalizer_workflow)
        self.assertIn("inputs.phase == 'closure'", finalizer_workflow)
        self.assertIn("inputs.phase != 'closure'", finalizer_workflow)
        self.assertIn("environment: adp-devlake-finalizer", finalizer_workflow)
        self.assertIn('finalize.py --mode manual --action "$ACTION"', finalizer_workflow)
        self.assertEqual(json.loads(checkpoint.read_text())["batches"], {"window-00":
                         self.campaign._digest(self.batches[0])})

    def test_missing_or_failed_recovery_does_not_qualify(self):
        self.run_at(0)
        del self.batches[1]["recovery"]["finalization"]
        self.write_private(self.pilot / "window-01.json", self.batches[1])
        report = self.run_at(1)
        self.assertEqual(report["recovery"]["checks"]["finalization"], "unavailable")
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
    def test_missing_date_time_validator_refuses_before_checkpoint(self):
        from unittest.mock import patch
        import campaign_schema

        with patch.dict(campaign_schema.VALIDATORS["batch"].format_checker.checkers, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "batch does not match campaign schema"):
                self.run_at(0)
        self.assertFalse((self.pilot / "checkpoint.json").exists())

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


def provider_fixture(source_revision, run_id, run_attempt):
    from provider_evidence import PROVIDERS

    selection = {"source_revision": source_revision, "providers": {
        provider: {"tenant_id": "tenant-one", "project_id": "project-one",
                   "connection_id": f"connection-{provider}", "connection_revision": 1,
                   "binding_id": f"binding-{provider}", "binding_revision": 1, "source_generation": 1,
                   "record_id": f"native-{provider}", "record_type": "native-scope", "record_revision": "r1"}
        for provider in PROVIDERS}}
    evidence = {provider: {"revision": revision, "source_revision": source_revision,
                           "run_id": run_id, "run_attempt": run_attempt,
                           "evidence_ref": f"protected-{provider}-readback", "outcome": "pass"}
                for provider, revision in selection["providers"].items()}
    return selection, evidence


class ProtectedVerdictHost:
    def __init__(self):
        from provider_evidence import selection_digest

        self.provider_selection, provider_evidence = provider_fixture("a" * 40, "accepted-run", 1)
        self.bindings = [{"repository": "example/insights", "issue_number": number,
                          "requirement_revision": revision * 64}
                         for number, revision in ((11, "a"), (12, "b"))]
        self.verdict = {"run_id": "accepted-run", "run_attempt": 1, "phase": "closure", "status": "accepted",
                        "receipt_ref": "protected-final-receipt", "requirements": self.bindings,
                        "provider_evidence": provider_evidence,
                        "provider_revisions_digest": selection_digest(self.provider_selection, "a" * 40),
                        "acceptance": {f"{kind}-{index:02}": "pass" for kind in ("AC", "SCN")
                                       for index in range(1, 6)}}
        self.issues = {item["issue_number"]: {**item, "state": "open", "closure_key": None}
                       for item in self.bindings}
        self.closes = []
        self.lose_ack = False
        self.race = False
        self.race_provider = False
        self.stop_on_number = None

    def read_final_verdict(self, run_id):
        return self.verdict

    def read_current_provider_revisions(self, run_id):
        return self.provider_selection

    def read_accepted_issues(self, run_id):
        return self.bindings

    def read_issue(self, repository, number):
        return dict(self.issues[number])

    def close_issue_if_current(self, repository, number, revision, closure_key, provider_digest):
        if self.race_provider:
            self.provider_selection["providers"]["linear"]["binding_revision"] += 1
        from provider_evidence import verify
        if provider_digest != verify(self.verdict["provider_evidence"], self.provider_selection,
                                     self.provider_selection["source_revision"], self.verdict["run_id"],
                                     self.verdict["run_attempt"]):
            raise ValueError("protected provider revision is stale")
        if number == self.stop_on_number:
            raise ConnectionError("closure unavailable before write")
        issue = self.issues[number]
        if self.race:
            issue["requirement_revision"] = "c" * 64
        if issue["state"] != "open" or issue["requirement_revision"] != revision:
            raise ValueError("protected test host refused a changed revision")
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

    def test_changed_verdict_during_preflight_refuses_all_writes(self):
        original_read = self.host.read_issue

        def change_verdict(repository, number):
            observed = original_read(repository, number)
            if number == 12:
                self.host.verdict["status"] = "superseded"
            return observed

        self.host.read_issue = change_verdict
        with self.assertRaisesRegex(ValueError, "protected verdict or accepted requirements changed"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [])

    def test_boolean_run_attempt_cannot_replay_numeric_verdict(self):
        original_read = self.host.read_issue

        def change_verdict(repository, number):
            observed = original_read(repository, number)
            if number == 12:
                self.host.verdict["run_attempt"] = True
            return observed

        self.host.read_issue = change_verdict
        with self.assertRaisesRegex(ValueError, "protected verdict or accepted requirements changed"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [])

    def test_changed_accepted_bindings_after_first_write_refuses_second(self):
        original_close = self.host.close_issue_if_current

        def change_bindings(repository, number, revision, closure_key, provider_digest):
            original_close(repository, number, revision, closure_key, provider_digest)
            if number == 11:
                self.host.bindings[1]["requirement_revision"] = "c" * 64

        self.host.close_issue_if_current = change_bindings
        with self.assertRaisesRegex(ValueError, "protected verdict or accepted requirements changed"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [11])
        self.assertEqual(self.host.issues[12]["state"], "open")

    def test_changed_final_verdict_after_last_write_cannot_report_completion(self):
        original_close = self.host.close_issue_if_current

        def change_verdict(repository, number, revision, closure_key, provider_digest):
            original_close(repository, number, revision, closure_key, provider_digest)
            if number == 12:
                self.host.verdict["status"] = "superseded"

        self.host.close_issue_if_current = change_verdict
        with self.assertRaisesRegex(ValueError, "protected verdict or accepted requirements changed"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [11, 12])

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

    def test_host_revision_race_refuses_close_and_unrelated_close_cannot_replay(self):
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
        for observation in self.host.verdict["provider_evidence"].values():
            observation["run_attempt"] = 2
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

    def test_missing_stale_or_racing_provider_proof_never_closes(self):
        import copy

        for provider in ("slack", "jenkins"):
            with self.subTest(provider=provider):
                self.host.verdict["provider_evidence"].pop(provider)
                with self.assertRaisesRegex(ValueError, "seven current provider"):
                    self.consume("accepted-run", self.host)
                self.assertEqual(self.host.closes, [])
                _, self.host.verdict["provider_evidence"] = provider_fixture("a" * 40, "accepted-run", 1)
        previous = copy.deepcopy(self.host.provider_selection)
        self.host.provider_selection["providers"]["linear"]["binding_revision"] += 1
        with self.assertRaisesRegex(ValueError, "stale"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [])
        self.host.provider_selection = previous
        self.host.provider_selection["providers"]["linear"]["project_id"] = "foreign-project"
        with self.assertRaisesRegex(ValueError, "stale"):
            self.consume("accepted-run", self.host)
        self.host.provider_selection = previous
        self.host.verdict["acceptance"]["AC-05"] = "not_run"
        with self.assertRaisesRegex(ValueError, "not eligible"):
            self.consume("accepted-run", self.host)
        self.host.verdict["acceptance"]["AC-05"] = "pass"
        self.host.race_provider = True
        with self.assertRaisesRegex(ValueError, "stale"):
            self.consume("accepted-run", self.host)
        self.assertEqual(self.host.closes, [])



if __name__ == "__main__":
    unittest.main()


class PilotEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.plan = json.loads((SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_text())
        self.rows = [row for row in self.plan["criteria"] if row["story"] != "S08"]
        self.pins = {"source_revision": "a" * 40, "definition_revision": "b" * 40,
                     "run_id": "123", "run_attempt": "2",
                     "component_digests": {name: "c" * 64 for name in VERIFY.COMPONENTS}}
        self.readbacks = {}
        self.manifest = {**self.pins, "criteria": {}}
        for row in self.rows:
            criterion_id = row["criterion_id"]
            receipt = {**self.pins, "criterion_id": criterion_id, "scenario_id": row["scenario_id"],
                       "outcome": "not-run", "observer": "independent-test-reader",
                       "evidence_ref": "protected-observation"}
            if criterion_id == "S09-AC-01":
                receipt["outcome"] = "pass"
                images = {component: {"digest": "sha256:" + digit * 64,
                                      "schema_sha256": "a" * 64, "patches_sha256": "e" * 64,
                                      "upstream": "pinned-fixture-revision",
                                      "platform": "linux/amd64",
                                      "runtime": ({"no_dsn_health": True,
                                                  "linked_provider_functions": 3, "linked_symbols": 3,
                                                  "linked_function_names": ["plugins/github/api.RemoteScopes",
                                                                            "plugins/jira/api.RemoteScopes",
                                                                            "adp/providers.Discover"]}
                                                 if component == "api" else
                                                 {"verify_package": True,
                                                  "linked_extractors": 2, "linked_symbols": 2})}
                          for component, digit in (("api", "b"), ("worker", "c"))}
                receipt.update(observer="independent-clean-build-source",
                               evidence_ref=row["scenario_reference"],
                               observations={"clean_build": {
                                   "scope": "two-independent-clean-workspace-builds",
                                   "runs": [images, images]}})
            raw = json.dumps(receipt, sort_keys=True).encode()
            self.readbacks[criterion_id] = raw
            self.manifest["criteria"][criterion_id] = {
                "ref": criterion_id, "sha256": VERIFY.hashlib.sha256(raw).hexdigest()}

    def evaluate(self):
        return VERIFY.pilot_document(self.manifest, self.plan, self.readbacks.__getitem__)

    def test_all_original_required_criteria_produce_schema_valid_offline_summary(self):
        self.assertEqual(len(self.rows), 46)
        self.assertEqual(len([row for row in self.plan["criteria"] if row["story"] != "S14"]), 44)
        summary = self.evaluate()
        self.assertEqual((summary["status"], summary["required_passed"], summary["required_not_run"]),
                         ("fail", 1, 45))
        self.assertEqual(summary["independent_verification"], "offline-only")
        import jsonschema
        schema = json.loads(SOURCE.with_name("campaign.schema.json").read_text())
        jsonschema.Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/pilot_summary"}).validate(summary)
        with self.assertRaisesRegex(ValueError, "independent pilot observations"):
            VERIFY.pilot_document(self.manifest, self.plan)

    def test_four_recovery_and_retry_rows_remain_not_run_without_live_readbacks(self):
        originals = ("S07-AC-02", "S07-AC-03", "S07-AC-04", "S09-AC-03")
        summary = self.evaluate()
        self.assertEqual(summary["status"], "fail")
        self.assertEqual(summary["required_not_run"], 45)
        self.assertEqual({criterion_id: summary["criteria"][criterion_id]["outcome"]
                          for criterion_id in originals}, dict.fromkeys(originals, "not-run"))
        for criterion_id in originals:
            row = next(row for row in self.plan["criteria"] if row["criterion_id"] == criterion_id)
            reference = row["scenario_reference"]
            with self.subTest(criterion_id=criterion_id):
                row["scenario_reference"] = "modules/insights/tests/devlake_poc/test_s07.py::test_freshness_and_bounds"
                with self.assertRaisesRegex(ValueError, "frozen mapping"):
                    self.evaluate()
                row["scenario_reference"] = reference

    def test_missing_and_failed_criteria_cannot_pass(self):
        removed = self.rows[0]["criterion_id"]
        self.manifest["criteria"].pop(removed)
        with self.assertRaisesRegex(ValueError, "missing 1 required criteria"):
            self.evaluate()
        self.manifest["criteria"][removed] = {"ref": removed,
                                                 "sha256": VERIFY.hashlib.sha256(self.readbacks[removed]).hexdigest()}
        for outcome, count in (("fail", "required_failed"), ("skipped", "required_skipped"),
                               ("not-run", "required_not_run")):
            with self.subTest(outcome=outcome):
                receipt = json.loads(self.readbacks[removed])
                receipt["outcome"] = outcome
                self.readbacks[removed] = json.dumps(receipt, sort_keys=True).encode()
                self.manifest["criteria"][removed]["sha256"] = VERIFY.hashlib.sha256(self.readbacks[removed]).hexdigest()
                summary = self.evaluate()
                self.assertEqual((summary["status"], summary[count], summary["required_passed"]),
                                 ("fail", 45 if outcome == "not-run" else 1, 1))

    def test_unqualified_receipt_cannot_promote_missing_producer(self):
        for criterion_id in ("S07-AC-01", "S09-AC-02"):
            with self.subTest(criterion_id=criterion_id):
                original = self.readbacks[criterion_id]
                receipt = json.loads(original)
                receipt["outcome"] = "pass"
                raw = json.dumps(receipt, sort_keys=True).encode()
                self.readbacks[criterion_id] = raw
                self.manifest["criteria"][criterion_id]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
                with self.assertRaisesRegex(ValueError, "independent live pass oracle"):
                    self.evaluate()
                self.readbacks[criterion_id] = original
                self.manifest["criteria"][criterion_id]["sha256"] = VERIFY.hashlib.sha256(original).hexdigest()

    def test_missing_independent_source_and_changed_scenario_fail(self):
        criterion_id = self.rows[0]["criterion_id"]
        self.readbacks.pop(criterion_id)
        with self.assertRaisesRegex(ValueError, "independent readback is missing"):
            self.evaluate()
        receipt = {**self.pins, "criterion_id": criterion_id, "scenario_id": "different",
                   "outcome": "pass", "observer": "independent-test-reader",
                   "evidence_ref": "protected-observation"}
        self.readbacks[criterion_id] = json.dumps(receipt, sort_keys=True).encode()
        self.manifest["criteria"][criterion_id]["sha256"] = VERIFY.hashlib.sha256(self.readbacks[criterion_id]).hexdigest()
        with self.assertRaisesRegex(ValueError, "provenance"):
            self.evaluate()

    def test_changed_readback_or_run_revision_and_component_pins_refuse(self):
        criterion_id = self.rows[0]["criterion_id"]
        self.readbacks[criterion_id] += b" "
        with self.assertRaisesRegex(ValueError, "digest differs"):
            self.evaluate()
        self.readbacks[criterion_id] = self.readbacks[criterion_id].strip()
        for field, value in (("run_id", "456"), ("source_revision", "different"),
                             ("definition_revision", "different"), ("run_attempt", "3"),
                             ("component_digests", {**self.pins["component_digests"], "mapper": "d" * 64})):
            with self.subTest(field=field):
                self.manifest[field] = value
                with self.assertRaisesRegex(ValueError, "provenance"):
                    self.evaluate()
                self.manifest[field] = self.pins[field]


class PilotWorkflowContractTests(FreshnessWindowTests):
    def test_private_manifest_is_bound_to_admitted_campaign(self):
        from resume_campaign import campaign_from_manifest

        path = self.pilot / "manifest.json"
        self.write_private(path, {"campaign_id": "pilot-fixture", "source_revision": self.revision})
        clock = lambda: self.start + timedelta(hours=1)
        self.assertEqual(campaign_from_manifest(self.root, path, self.revision, clock), "pilot-fixture")
        for altered in ({"campaign_id": "other", "source_revision": self.revision},
                        {"campaign_id": "pilot-fixture", "source_revision": "other"}):
            self.write_private(path, altered)
            with self.assertRaisesRegex(ValueError, "campaign or source revision"):
                campaign_from_manifest(self.root, path, self.revision, clock)
        with self.assertRaisesRegex(ValueError, "protected campaign root"):
            campaign_from_manifest(self.root, self.root / "outside.json", self.revision, clock)

    def test_dispatch_job_and_artifact_match_native_pilot_contract(self):
        proposal = json.loads((SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json").read_text())

        def find_pilot(value):
            if isinstance(value, dict):
                if value.get("criterion_id") == "pilot.workflow":
                    return value
                for item in value.values():
                    found = find_pilot(item)
                    if found:
                        return found
            elif isinstance(value, list):
                for item in value:
                    found = find_pilot(item)
                    if found:
                        return found
            return None

        native = find_pilot(proposal)
        self.assertEqual(native["required_jobs"], ["qualify"])
        self.assertEqual(native["artifacts"][0]["name"], "devlake-pilot-{run_id}-{run_attempt}")
        workflow = (SOURCE.parents[4] / native["path"]).read_text()
        reusable = (SOURCE.parents[4] / ".github/workflows/_devlake-poc-window.yml").read_text()
        self.assertIn("phase:\n        description: Qualification phase", workflow)
        self.assertIn("options: [pilot, billing-reconciliation]", workflow)
        self.assertIn("inputs.phase == 'pilot'", workflow)
        billing = workflow.split("  billing-reconciliation:\n", 1)[1].split("\n  qualify:", 1)[0]
        self.assertIn("inputs.phase == 'billing-reconciliation'", billing)
        self.assertIn("github.event_name == 'workflow_dispatch'", billing)
        self.assertIn("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)", billing)
        self.assertIn("environment: adp-devlake-campaign", billing)
        self.assertIn("--reconcile-billing", billing)
        self.assertIn("launch_manifest: ${{ inputs.launch_manifest }}", workflow)
        self.assertIn("  qualify:\n", workflow)
        self.assertIn("needs: [window-11]", workflow)
        self.assertIn("name: devlake-pilot-${{ github.run_id }}-${{ github.run_attempt }}", workflow)
        self.assertIn("uses: actions/upload-artifact@v4\n        with:\n          name: devlake-pilot-${{ github.run_id }}-${{ github.run_attempt }}", workflow)
        self.assertIn("path: ${{ runner.temp }}/summary.json", workflow)
        self.assertIn("if-no-files-found: error", workflow)
        self.assertIn("--output \"$RUNNER_TEMP/summary.json\"", workflow)
        self.assertIn("checkpoint_store.py restore-final", workflow)
        self.assertIn("checkpoint_store.py run-window", reusable)
        self.assertIn("role-duration-seconds: 21600", reusable)
        self.assertIn("ADP_DEVLAKE_STORE_CONFIG: ${{ secrets.ADP_DEVLAKE_STORE_CONFIG }}", reusable)
        self.assertIn("--campaign-id \"$CAMPAIGN_ID\"", workflow + reusable)


class SourceWorkflowReadbackTests(unittest.TestCase):
    def setUp(self):
        PilotEvidenceTests.setUp(self)
        sys.path.insert(0, str(SOURCE.parent))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE.parent)))
        import io
        import zipfile
        source_spec = importlib.util.spec_from_file_location("source_reader", SOURCE.with_name("source_reader.py"))
        source_reader = importlib.util.module_from_spec(source_spec)
        source_spec.loader.exec_module(source_reader)

        self.reader_module = source_reader
        self.source_run = 200
        self.source_attempt = 1
        self.bindings = {}
        self.by_artifact = {}
        for index, row in enumerate(self.rows):
            receipt = json.loads(self.readbacks[row["criterion_id"]])
            receipt.setdefault("observations", {})["probe"] = {"measured": 1}
            self.readbacks[row["criterion_id"]] = json.dumps(receipt, sort_keys=True).encode()
            self.manifest["criteria"][row["criterion_id"]]["sha256"] = VERIFY.hashlib.sha256(self.readbacks[row["criterion_id"]]).hexdigest()
            criterion_id = row["criterion_id"]
            artifact_id = str(1000 + index)
            self.manifest["criteria"][criterion_id]["ref"] = artifact_id
            self.by_artifact[artifact_id] = self.readbacks[criterion_id]
            self.bindings[criterion_id] = {"workflow": ".github/workflows/approved-source.yml",
                                           "job": "live-observe", "artifact": f"{criterion_id}-{{run_id}}-{{run_attempt}}",
                                           "dispatch_revision": "c" * 40}
            if criterion_id == "S09-AC-01":
                self.bindings[criterion_id].update(
                    workflow=".github/workflows/devlake-poc-s09-build-source.yml",
                    job="observe", artifact="devlake-s09-ac01-{run_id}-{run_attempt}")
        self.authority = {"scope": "independent-authority-readback", "artifact_id": "99",
                          "dispatch_revision": "c" * 40,
                          "receipt_sha256": "f" * 64}
        self.native_repair = {"scope": "independent-native-fixture-repair-observation",
                              "campaign_run_id": self.pins["run_id"],
                              "campaign_run_attempt": self.pins["run_attempt"],
                              "source_revision": self.pins["source_revision"],
                              "definition_revision": self.pins["definition_revision"],
                              "invocation_sha256": VERIFY.hashlib.sha256(b"orch:00000000-0000-4000-8000-000000000005").hexdigest(),
                              "gateway_sha256": "e" * 64, "merge_sha": "b" * 40,
                              "flow_id_sha256": "1" * 64, "worker_report_sha256": "2" * 64,
                              "worker_exit_sha256": "3" * 64, "rotation_sha256": "4" * 64,
                              "failed_workflow_run_sha256": "5" * 64, "successor_node_sha256": "6" * 64,
                              "credential_epoch": 2}
        import recovery_scenario
        self.manifest["requirements"] = [{"issue_number": 8888, "body_sha256": "e" * 64}]
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256((
            SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
        ).read_bytes()).hexdigest()
        mapping_selection = {"source_revision": self.manifest["source_revision"],
                             "mapping_sha256": self.manifest["acceptance_mapping_sha256"]}
        mapping_binding_digest = hashlib.sha256(json.dumps(
            mapping_selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.native = {**self.pins, "observer": "protected-native-source", "evidence_ref": "protected-native-readback",
                       "unresolved_operations": [], "authority_snapshot_valid": True,
                       "requirements_snapshot_matches": True, "human_interventions": 0,
                       "live_profile_contract_verified": True,
                       "unattended": {"resume_qualified": True, "repair_qualified": True},
                       "observations": {"authority": self.authority,
                                        "requirements": {"scope": "pinned-requirements-readback",
                                                         "issue_count": 1, "snapshot_sha256": "a" * 64},
                                        "acceptance_mapping": {"scope": "pinned-acceptance-mapping-readback",
                                                               "source_revision": self.manifest["source_revision"],
                                                               "mapping_sha256": self.manifest["acceptance_mapping_sha256"],
                                                               "criterion_count": 49, "pilot_criterion_count": 46,
                                                               "selector_count": 39, "selectors_sha256": "a" * 64,
                                                               "plan_binding_sha256": mapping_binding_digest},
                                        "gateway": {"accepted_mapping_sha256": mapping_binding_digest,
                                                    "accepted_requirements_sha256": VERIFY.hashlib.sha256(json.dumps(
                                                        [(8888, "e" * 64)], separators=(",", ":")).encode()).hexdigest(),
                                                    "human_decisions": {"scope": "bounded-human-decision-measurement",
                                                                        "decision_count": 0, "ledger_sha256": "a" * 64},
                                                    "flow_unresolved_action_count": 0,
                                                    "flow_unverified_success_count": 0},
                                        "checkpoint": {"operation_id_sha256": VERIFY.hashlib.sha256(b"timed-soak-operation-1").hexdigest(),
                                                       "window_count": 12, "freshness": {"status": "pass"},
                                                       "bounds": {"status": "pass"},
                                                       "continuation": {"scope": "offline-evidence-evaluation",
                                                                        "status": "pass", "scenario": "AC-02-c3"}},
                                        "fixture_operation": self.native_repair,
                                        "recovery_scenario": recovery_scenario.receipt(self.native_repair)}}
        from provider_evidence import from_measurement, selection_digest

        selection, _ = provider_fixture(self.pins["source_revision"], self.pins["run_id"], self.pins["run_attempt"])
        self.manifest["provider_selection"] = selection
        measurement = {"scope": "live-source-measurement", "source_revision": self.pins["source_revision"],
                       "provider_selection_digest": selection_digest(selection, self.pins["source_revision"]),
                       "observations": {provider: {"revision": current, "response_sha256": "a" * 64,
                                                   "binding_sha256": "b" * 64}
                                        for provider, current in selection["providers"].items()}}
        measurement["observations"].update({"github": {"response_sha256": "a" * 64},
                                            "jira": {"response_sha256": "b" * 64},
                                            "profile": {"revision": 5, "response_sha256": "c" * 64}})
        provider_raw = json.dumps(measurement, sort_keys=True).encode()
        self.manifest["provider_receipt"] = {"ref": "2044", "sha256": VERIFY.hashlib.sha256(provider_raw).hexdigest()}
        self.by_artifact["2044"] = provider_raw
        self.bindings["providers"] = {"workflow": ".github/workflows/devlake-poc-provider-profile.yml",
                                      "job": "observe", "artifact": "devlake-provider-profile-{run_id}-{run_attempt}",
                                      "dispatch_revision": "c" * 40}
        self.native["provider_evidence"] = from_measurement(
            provider_raw, "2044", selection, self.pins["source_revision"], self.pins["run_id"], self.pins["run_attempt"])
        native_raw = json.dumps(self.native, sort_keys=True).encode()
        self.manifest["native_receipt"] = {"ref": "2042", "sha256": VERIFY.hashlib.sha256(native_raw).hexdigest()}
        self.by_artifact["2042"] = native_raw
        self.bindings["native"] = {"workflow": ".github/workflows/approved-source.yml",
                                   "job": "live-observe", "artifact": "native-{run_id}-{run_attempt}",
                                   "dispatch_revision": "c" * 40}
        self.selected = {field: self.pins[field] for field in ("source_revision", "definition_revision",
                                                                "run_id", "run_attempt")}
        self.selected["dispatch_revision"] = "c" * 40
        self.selected["provider_selection"] = selection
        self.artifact_name = "devlake-pilot-123-2"
        self.zipfile = zipfile
        self.io = io

    def github(self, path):
        prefix = "repos/aws-e/adp/actions/"
        self.assertTrue(path.startswith(prefix))
        item = path.removeprefix(prefix)
        if item.startswith("artifacts/"):
            artifact_id = item.split("/")[1]
            if item.endswith("/zip"):
                archive = self.io.BytesIO()
                with self.zipfile.ZipFile(archive, "w") as bundle:
                    bundle.writestr("observation.json", self.by_artifact[artifact_id])
                return archive.getvalue()
            criterion_id = next((key for key, spec in self.manifest["criteria"].items()
                                 if spec["ref"] == artifact_id), "providers" if artifact_id == "2044" else "native")
            selected_build = criterion_id == "S09-AC-01"
            selected_provider = criterion_id == "providers"
            name = ("devlake-s09-ac01-201-1" if selected_build else
                    "devlake-provider-profile-202-1" if selected_provider else f"{criterion_id}-200-1")
            metadata = {"name": name, "expired": False,
                        "workflow_run": {"id": 201 if selected_build else 202 if selected_provider else 200,
                                         "head_sha": "c" * 40}}
        elif item in ("runs/200", "runs/201", "runs/202"):
            selected_build = item == "runs/201"
            selected_provider = item == "runs/202"
            metadata = {"id": 201 if selected_build else 202 if selected_provider else 200, "head_sha": "c" * 40,
                        "conclusion": "success", "event": "workflow_dispatch", "run_attempt": 1,
                        "path": (".github/workflows/devlake-poc-s09-build-source.yml@refs/heads/main"
                                 if selected_build else ".github/workflows/devlake-poc-provider-profile.yml@refs/heads/main"
                                 if selected_provider else ".github/workflows/approved-source.yml@refs/heads/main")}
        elif item in ("runs/200/attempts/1/jobs?per_page=100", "runs/201/attempts/1/jobs?per_page=100",
                      "runs/202/attempts/1/jobs?per_page=100"):
            selected_build = item.startswith("runs/201/")
            selected_provider = item.startswith("runs/202/")
            metadata = {"total_count": 1, "jobs": [{"name": "observe" if selected_build or selected_provider else "live-observe",
                                                  "conclusion": "success", "run_id": 201 if selected_build else 202 if selected_provider else 200,
                                                  "runner_name": "protected-runner"}]}
        else:
            self.fail(f"unexpected source path: {path}")
        return json.dumps(metadata).encode()

    def _assert_offline_scenario_does_not_qualify_pilot(self, criterion_id):
        import os

        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SOURCE.parents[4]).decode().strip()
        self.manifest["source_revision"] = revision
        for row_id, reference in self.manifest["criteria"].items():
            observed = json.loads(self.by_artifact[reference["ref"]])
            observed["source_revision"] = revision
            raw = json.dumps(observed, sort_keys=True).encode()
            self.by_artifact[reference["ref"]] = raw
            reference["sha256"] = hashlib.sha256(raw).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "manifest.json"
            output = Path(directory) / "observation.json"
            mapping = SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
            self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(mapping.read_bytes()).hexdigest()
            manifest_path.write_text(json.dumps(self.manifest))
            manifest_path.chmod(0o600)
            result = subprocess.run([sys.executable, str(SOURCE.with_name("criterion_execution.py")),
                                     "--manifest", str(manifest_path), "--plan", str(mapping),
                                     "--criterion-id", criterion_id, "--output", str(output)],
                                    cwd=SOURCE.parents[4], env={**os.environ, "GITHUB_ACTIONS": "true"},
                                    capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(output.read_bytes())
            self.assertEqual(receipt["outcome"], "not-run")
            self.assertEqual(receipt["observations"]["scenario_execution"]["status"], "pass")
        summary = VERIFY.pilot_document(self.manifest, self.plan, self.by_artifact.__getitem__)
        self.assertEqual(summary["status"], "fail")
        self.assertGreater(summary["required_not_run"], 0)
        self.assertEqual(summary["criteria"][criterion_id]["outcome"], "not-run")
        receipt["outcome"] = "pass"
        raw = json.dumps(receipt, sort_keys=True).encode()
        reference = self.manifest["criteria"][criterion_id]
        self.by_artifact[reference["ref"]] = raw
        reference["sha256"] = hashlib.sha256(raw).hexdigest()
        with self.assertRaisesRegex(ValueError, "offline scenario cannot earn a live outcome"):
            VERIFY.pilot_document(self.manifest, self.plan, self.by_artifact.__getitem__)

    def test_s02_offline_scenario_cannot_earn_live_pilot_pass(self):
        self._assert_offline_scenario_does_not_qualify_pilot("S02-AC-01")

    def test_s05_offline_scenario_cannot_earn_live_pilot_pass(self):
        self._assert_offline_scenario_does_not_qualify_pilot("S05-AC-01")

    def test_result_and_policy_proofs_refuse_generic_artifact_bindings(self):
        for story, observer, proof_key in (
                ("S06", "independent-result-projection-source", "result_projection"),
                ("S13", "independent-current-policy-source", "current_policy")):
            for number in range(1, 4):
                criterion_id = f"{story}-AC-{number:02}"
                artifact_id = self.manifest["criteria"][criterion_id]["ref"]
                receipt = json.loads(self.by_artifact[artifact_id])
                receipt.update(observer=observer, outcome="pass", observations={proof_key: {}})
                raw = json.dumps(receipt).encode()
                self.by_artifact[artifact_id] = raw
                self.manifest["criteria"][criterion_id]["sha256"] = hashlib.sha256(raw).hexdigest()
                reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
                with self.subTest(criterion_id=criterion_id), self.assertRaisesRegex(
                        ValueError, "protected criterion source"):
                    reader(artifact_id)

    def test_unimplemented_lineage_producer_cannot_earn_live_acceptance(self):
        for number in range(1, 4):
            criterion_id = f"S05-AC-{number:02}"
            row = next(row for row in self.plan["criteria"] if row["criterion_id"] == criterion_id)
            artifact_id = self.manifest["criteria"][criterion_id]["ref"]
            receipt = {**VERIFY._pilot_pins(self.manifest), "criterion_id": criterion_id,
                       "scenario_id": row["scenario_id"], "evidence_ref": row["scenario_reference"],
                       "observer": "independent-lineage-source", "outcome": "pass",
                       "observations": {"lineage": {"revisions": ["synthetic"]}}}
            raw = json.dumps(receipt).encode()
            self.manifest["criteria"][criterion_id]["sha256"] = hashlib.sha256(raw).hexdigest()
            for phase in ("pilot", "closure"):
                with self.subTest(criterion=criterion_id, phase=phase), self.assertRaisesRegex(
                        ValueError, "no independent live pass oracle"):
                    VERIFY._criterion_document(self.manifest, {criterion_id: row}, lambda reference: raw, phase)

    def test_results_and_policy_receipts_require_protected_source_in_both_phases(self):
        for story, observer, key in (("S06", "independent-result-projection-source", "result_projection"),
                                     ("S13", "independent-current-policy-source", "current_policy")):
            criterion_id = f"{story}-AC-01"
            row = next(row for row in self.plan["criteria"] if row["criterion_id"] == criterion_id)
            artifact_id = self.manifest["criteria"][criterion_id]["ref"]
            receipt = {**VERIFY._pilot_pins(self.manifest), "criterion_id": criterion_id,
                       "scenario_id": row["scenario_id"], "evidence_ref": row["scenario_reference"],
                       "observer": observer, "outcome": "not-run", "observations": {key: {}}}
            raw = json.dumps(receipt).encode()
            self.by_artifact[artifact_id] = raw
            self.manifest["criteria"][criterion_id]["sha256"] = hashlib.sha256(raw).hexdigest()
            previous = self.bindings[criterion_id]

            def github(path):
                if path == f"repos/aws-e/adp/actions/artifacts/{artifact_id}":
                    metadata = json.loads(self.github(path))
                    metadata["name"] = f"devlake-criterion-{criterion_id}-203-1"
                    metadata["workflow_run"]["id"] = 203
                    return json.dumps(metadata).encode()
                if path == "repos/aws-e/adp/actions/runs/203":
                    return json.dumps({"id": 203, "head_sha": "c" * 40, "conclusion": "success",
                                       "event": "workflow_dispatch", "run_attempt": 1,
                                       "path": ".github/workflows/devlake-poc-native-source.yml@refs/heads/main"}).encode()
                if path == "repos/aws-e/adp/actions/runs/203/attempts/1/jobs?per_page=100":
                    return json.dumps({"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                            "run_id": 203, "runner_name": "protected-runner"}]}).encode()
                return self.github(path)

            for phase in ("pilot", "closure"):
                reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
                with self.assertRaisesRegex(ValueError, "protected criterion source"):
                    reader(artifact_id)
            self.bindings[criterion_id] = {
                "workflow": ".github/workflows/devlake-poc-native-source.yml", "job": "observe",
                "artifact": "devlake-criterion-" + criterion_id + "-{run_id}-{run_attempt}",
                "dispatch_revision": "c" * 40}
            for phase in ("pilot", "closure"):
                reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, github)
                self.assertEqual(VERIFY._criterion_document(self.manifest, {criterion_id: row}, reader, phase)[
                    "criteria"][criterion_id]["outcome"], "not-run")
            self.bindings[criterion_id] = previous

    def test_bound_source_artifacts_match_native_envelope_in_synthetic_contract(self):
        from provider_evidence import selection_digest

        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        proof, decisions, scenario, provider_digest = VERIFY.native_pilot_observation(
            self.manifest, reader, self.selected, self.authority, self.native_repair)
        self.assertEqual(proof["observations"]["authority"], self.authority)
        self.assertEqual(decisions["decision_count"], 0)
        self.assertEqual(scenario["outcome"], "pass")
        self.assertEqual(provider_digest, selection_digest(self.selected["provider_selection"], self.pins["source_revision"]))
        with self.assertRaisesRegex(ValueError, "pilot criteria have failed"):
            VERIFY.live_pilot_document(self.manifest, self.plan, reader, self.selected,
                                       self.artifact_name, self.authority, self.native_repair)
        with self.assertRaisesRegex(ValueError, "authority proof"):
            VERIFY.native_pilot_observation(self.manifest, reader, self.selected,
                                       {**self.authority, "receipt_sha256": "d" * 64}, self.native_repair)
        with self.assertRaisesRegex(ValueError, "authority proof"):
            VERIFY.native_pilot_observation(self.manifest, reader, self.selected, None, None)

    def test_scn02_missing_or_altered_recovery_scenario_refuses_consumption(self):
        import copy

        for change in (lambda observations: observations.pop("recovery_scenario"),
                       lambda observations: observations["recovery_scenario"].update(outcome="not-run"),
                       lambda observations: observations["recovery_scenario"].update(successor_node_sha256="0" * 64),
                       lambda observations: observations["fixture_operation"].update(worker_exit_sha256="0" * 64)):
            native = copy.deepcopy(self.native)
            change(native["observations"])
            raw = json.dumps(native, sort_keys=True).encode()
            self.by_artifact["2042"] = raw
            self.manifest["native_receipt"]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
            reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
            with self.assertRaisesRegex(ValueError, "recovery scenario"):
                VERIFY.native_pilot_observation(self.manifest, reader, self.selected, self.authority, native["observations"]["fixture_operation"])

    def test_native_gateway_and_checkpoint_cannot_claim_unearned_pilot_pass(self):
        import copy

        mutations = (
            (("observations", "gateway", "human_decisions", "decision_count"), 1, "human intervention"),
            (("observations", "gateway", "human_decisions", "decision_count"), True, "measurements"),
            (("observations", "gateway", "human_decisions", "ledger_sha256"), "", "measurements"),
            (("observations", "gateway", "flow_unresolved_action_count"), 1, "unresolved actions"),
            (("observations", "gateway", "flow_unverified_success_count"), 1, "unresolved actions"),
            (("observations", "gateway", "flow_unverified_success_count"), -1, "measurements"),
            (("observations", "checkpoint", "window_count"), 11, "measurements"),
            (("observations", "checkpoint", "freshness", "status"), "fail", "measurements"),
            (("observations", "checkpoint", "bounds", "status"), "not-run", "measurements"),
            (("observations", "checkpoint", "continuation", "status"), "not_run", "measurements"),
            (("observations", "checkpoint", "continuation", "scope"), "self-claimed", "measurements"),
            (("unattended",), {"resume_qualified": True, "repair_qualified": False}, "claimed outcomes"),
            (("human_interventions",), 2, "claimed outcomes"),
            (("unresolved_operations",), ["claimed complete"], "claimed outcomes"),
            (("requirements_snapshot_matches",), False, "requirements snapshot"),
            (("observations", "gateway", "accepted_requirements_sha256"), "f" * 64, "requirements snapshot"),
            (("observations", "gateway", "accepted_mapping_sha256"), "f" * 64, "acceptance mapping"),
            (("observations", "acceptance_mapping", "plan_binding_sha256"), "f" * 64, "acceptance mapping"),
            (("observations", "acceptance_mapping", "selector_count"), 38, "acceptance mapping"),
            (("observations", "requirements"), None, "requirements snapshot"),
            (("observations", "requirements", "issue_count"), 2, "requirements snapshot"),
            (("observations", "requirements", "snapshot_sha256"), "0", "requirements snapshot"),
            (("observations", "requirements", "scope"), "self-claimed", "requirements snapshot"),
        )
        for path, value, message in mutations:
            with self.subTest(path=path, value=value):
                native = copy.deepcopy(self.native)
                target = native
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = value
                raw = json.dumps(native, sort_keys=True).encode()
                self.by_artifact["2042"] = raw
                self.manifest["native_receipt"]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
                reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
                with self.assertRaisesRegex(ValueError, message):
                    VERIFY.native_pilot_observation(self.manifest, reader, self.selected, self.authority, self.native_repair)

    def test_pre_soak_fixture_cannot_be_own_timed_continuation_or_change_attempt(self):
        import copy
        native = copy.deepcopy(self.native)
        native["observations"]["checkpoint"]["operation_id_sha256"] = self.native_repair["invocation_sha256"]
        raw = json.dumps(native, sort_keys=True).encode()
        self.by_artifact["2042"] = raw
        self.manifest["native_receipt"]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        with self.assertRaisesRegex(ValueError, "timed operation"):
            VERIFY.native_pilot_observation(self.manifest, reader, self.selected, self.authority, self.native_repair)
        altered = {**self.native_repair, "campaign_run_attempt": "3"}
        with self.assertRaisesRegex(ValueError, "native repair"):
            VERIFY.native_pilot_observation(self.manifest, reader, self.selected, self.authority, altered)

    def test_source_workflow_revision_is_pinned_separately_from_accepted_source(self):
        first = self.rows[0]["criterion_id"]
        self.assertNotEqual(self.bindings[first]["dispatch_revision"], self.manifest["source_revision"])
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        self.assertEqual(VERIFY.native_pilot_observation(
            self.manifest, reader, self.selected, self.authority, self.native_repair)[0]["observer"],
            "protected-native-source")
        self.bindings[first]["dispatch_revision"] = "a" * 40
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        with self.assertRaisesRegex(ValueError, "different release"):
            reader(self.manifest["criteria"][first]["ref"])
        self.bindings[first]["dispatch_revision"] = "invalid"
        with self.assertRaisesRegex(ValueError, "approved source workflow"):
            self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)

    def test_replayed_source_attempt_cannot_reuse_old_artifact(self):
        first = self.rows[0]["criterion_id"]
        def rerun(path):
            if path == "repos/aws-e/adp/actions/runs/200/attempts/2/jobs?per_page=100":
                return json.dumps({"total_count": 1, "jobs": [{"name": "live-observe",
                    "conclusion": "success", "run_id": 200, "runner_name": "protected-runner"}]}).encode()
            raw = self.github(path)
            if path == "repos/aws-e/adp/actions/runs/200":
                document = json.loads(raw)
                document["run_attempt"] = 2
                return json.dumps(document).encode()
            return raw
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, rerun)
        with self.assertRaisesRegex(ValueError, "approved bindings"):
            reader(self.manifest["criteria"][first]["ref"])

    def test_claimed_native_authority_cannot_replace_provider_readback(self):
        native = json.loads(json.dumps(self.native))
        native["observations"]["authority"]["artifact_id"] = "100"
        raw = json.dumps(native, sort_keys=True).encode()
        self.by_artifact["2042"] = raw
        self.manifest["native_receipt"]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        with self.assertRaisesRegex(ValueError, "authority proof"):
            VERIFY.native_pilot_observation(self.manifest, reader, self.selected, self.authority, self.native_repair)

    def test_missing_binding_or_wrong_artifact_and_provenance_refuse(self):
        first = self.rows[0]["criterion_id"]
        missing = dict(self.bindings)
        missing.pop(first)
        with self.assertRaisesRegex(ValueError, "inventory is incomplete"):
            self.reader_module.approved_reader(self.manifest, self.plan, missing, self.github)
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        with self.assertRaisesRegex(ValueError, "artifact name"):
            VERIFY.native_pilot_artifact(VERIFY.pilot_document(self.manifest, self.plan, reader),
                                         self.selected, "devlake-pilot-123-3", self.plan)
        for field in ("run_id", "source_revision", "definition_revision", "run_attempt"):
            with self.subTest(field=field):
                changed = dict(self.selected)
                changed[field] = "999" if field in ("run_id", "run_attempt") else "d" * 40
                with self.assertRaisesRegex(ValueError, field + "|native repair"):
                    VERIFY.native_pilot_observation(self.manifest, reader, changed, self.authority, self.native_repair)
        self.bindings[first]["artifact"] = "wrong-{run_id}-{run_attempt}"
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        with self.assertRaisesRegex(ValueError, "approved bindings"):
            reader(self.manifest["criteria"][first]["ref"])

    def test_private_fixture_without_github_context_never_writes_artifact(self):
        import os
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            output = Path(directory) / "summary.json"
            manifest.write_text(json.dumps(self.manifest))
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "false"}):
                result = subprocess.run([sys.executable, str(SOURCE), "--phase", "pilot",
                                         "--manifest", str(manifest), "--plan", str(SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"),
                                         "--output", str(output)], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("protected GitHub Actions context", result.stderr)
            self.assertFalse(output.exists())

    def test_cli_refuses_unqualified_sources_without_writing_artifact(self):
        import os
        from unittest.mock import patch

        original = self.reader_module.approved_reader
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "manifest.json"
            plan_path = Path(directory) / "plan.json"
            output_path = Path(directory) / "summary.json"
            manifest_path.write_text(json.dumps(self.manifest))
            plan_path.write_text(json.dumps(self.plan))
            environ = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": "c" * 40,
                       "ADP_DEVLAKE_WORKFLOW_SHA": "c" * 40,
                       "adp_source_revision": self.pins["source_revision"],
                       "adp_definition_revision": self.pins["definition_revision"],
                       "GITHUB_RUN_ID": self.pins["run_id"], "GITHUB_RUN_ATTEMPT": self.pins["run_attempt"],
                       "ADP_DEVLAKE_SOURCE_BINDINGS": json.dumps(self.bindings),
                       "ADP_DEVLAKE_AUTHORITY_CONFIG": "/private/authority.json",
                       "ADP_DEVLAKE_NATIVE_SOURCE_CONFIG": "/private/native.json"}
            fixture_operation = {"campaign_run_id": self.pins["run_id"],
                                 "campaign_run_attempt": self.pins["run_attempt"],
                                 "source_revision": self.pins["source_revision"],
                                 "definition_revision": self.pins["definition_revision"]}
            with patch.dict(os.environ, environ), patch.dict(sys.modules, {
                    "source_reader": self.reader_module,
                    "authority_readback": __import__("types").SimpleNamespace(observe=lambda *_: self.authority),
                    "native_recovery": __import__("types").SimpleNamespace(observe=lambda *_: self.native_repair),
                    "provider_profile_source": __import__("types").SimpleNamespace(
                        private_json=lambda path: {"fixture_operation": fixture_operation} if path == "/private/native.json" else {})}), \
                    patch.object(self.reader_module, "approved_reader",
                                 side_effect=lambda manifest, plan, bindings: original(manifest, plan, bindings, self.github)), \
                    patch("sys.stdout", self.io.StringIO()):
                self.assertEqual(VERIFY.main(["--phase", "pilot", "--manifest", str(manifest_path),
                                              "--plan", str(plan_path), "--output", str(output_path)]), 1)
            self.assertFalse(output_path.exists())

    def test_cli_refuses_wrong_source_provenance_without_writing(self):
        first = self.rows[0]["criterion_id"]
        artifact_id = self.manifest["criteria"][first]["ref"]
        original = self.github

        def changed(path):
            result = original(path)
            if path.endswith(f"/artifacts/{artifact_id}"):
                metadata = json.loads(result)
                metadata["workflow_run"]["head_sha"] = "wrong"
                return json.dumps(metadata).encode()
            return result

        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, changed)
        with self.assertRaisesRegex(ValueError, "different release"):
            reader(artifact_id)

    def test_missing_and_stale_seven_provider_readback_reject_original_pass(self):
        import copy

        original = copy.deepcopy(self.native)
        reader = self.by_artifact.__getitem__
        for changed in (None, {"binding_revision": 2}, {"source_generation": 2}):
            with self.subTest(changed=changed):
                self.native = copy.deepcopy(original)
                if changed is None:
                    self.native["provider_evidence"].pop("slack")
                else:
                    self.native["provider_evidence"]["slack"]["revision"].update(changed)
                raw = json.dumps(self.native, sort_keys=True).encode()
                self.by_artifact["2042"] = raw
                self.manifest["native_receipt"]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
                with self.assertRaisesRegex(ValueError, "native provider proof differs|stale"):
                    VERIFY.native_pilot_observation(self.manifest, reader, self.selected, self.authority, self.native_repair)
        self.native = original
        raw = json.dumps(original, sort_keys=True).encode()
        self.by_artifact["2042"] = raw
        self.manifest["native_receipt"]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
        summary = VERIFY.native_pilot_observation(self.manifest, reader, self.selected, self.authority, self.native_repair)
        from provider_evidence import selection_digest
        self.assertEqual(summary[3], selection_digest(self.selected["provider_selection"], self.pins["source_revision"]))
        self.assertEqual(VERIFY.pilot_document(self.manifest, self.plan, reader)["status"], "fail")

    def test_independent_provider_receipt_cannot_be_missing_or_stale(self):
        import copy

        original = copy.deepcopy(self.manifest["provider_receipt"])
        measurement = json.loads(self.by_artifact["2044"])
        for change in ("missing", "digest", "revision", "binding", "selection"):
            with self.subTest(change=change):
                altered = copy.deepcopy(measurement)
                if change == "missing":
                    self.manifest.pop("provider_receipt")
                elif change == "digest":
                    self.manifest["provider_receipt"]["sha256"] = "0" * 64
                else:
                    if change == "revision":
                        altered["observations"]["slack"]["revision"]["binding_revision"] += 1
                    elif change == "binding":
                        altered["observations"].pop("slack")
                    else:
                        altered["provider_selection_digest"] = "0" * 64
                    raw = json.dumps(altered, sort_keys=True).encode()
                    self.by_artifact["2044"] = raw
                    self.manifest["provider_receipt"] = {"ref": "2044", "sha256": VERIFY.hashlib.sha256(raw).hexdigest()}
                with self.assertRaisesRegex(ValueError, "provider readback|provider measurement|measurement is missing"):
                    VERIFY.native_pilot_observation(self.manifest, self.by_artifact.__getitem__,
                                                    self.selected, self.authority, self.native_repair)
                self.manifest["provider_receipt"] = copy.deepcopy(original)
                self.by_artifact["2044"] = json.dumps(measurement, sort_keys=True).encode()



class ProviderProfileSourceTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        import io
        self.patch = patch
        self.io = io
        source = Path(__file__).resolve().parents[2] / "poc" / "devlake" / "provider_profile_source.py"
        spec = importlib.util.spec_from_file_location("provider_profile_source", source)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        sys.path.insert(0, str(source.parent))
        self.addCleanup(lambda: sys.path.remove(str(source.parent)))
        self.config = {
            "source_revision": "a" * 40,
            "allowed_hosts": ["api.github.com", "jira.invalid", "gateway.invalid"],
            "providers": {
                "github": {"url": "https://api.github.com/repos/example/repo", "authorization": "Bearer private-provider",
                           "native_id": "35", "namespace": "27", "owner_login": "example"},
                "jira": {"url": "https://jira.invalid/rest/agile/1.0/board/12", "authorization": "Bearer private-provider",
                         "native_id": "12", "namespace": "jira.invalid", "project_id": "7", "project_key": "PLAN"},
            },
            "gateway": {"profile_url": "https://gateway.invalid/api/v1/products/p/projects/q",
                        "bindings_url": "https://gateway.invalid/api/v1/products/p/projects/q/bindings",
                        "authorization": "Bearer private-gateway", "tenant_id": "t",
                        "product_id": "p", "project_id": "q"},
        }
        self.responses = {
            self.config["providers"]["github"]["url"]: {"id": 35, "name": "repo",
                                                     "owner": {"id": 27, "login": "example"}},
            self.config["providers"]["jira"]["url"]: {"id": 12, "name": "Project", "type": "scrum",
                                                   "self": "https://jira.invalid/rest/agile/1.0/board/12",
                                                   "location": {"projectId": 7, "projectKey": "PLAN"}},
        }
        refs = {}
        proofs = []
        bindings = []
        for provider, kind, field, native_id in (("github", "repository", "repositories", "35"),
                                                 ("jira", "tracker", "trackers", "12")):
            namespace = self.config["providers"][provider]["namespace"]
            native_name = self.responses[self.config["providers"][provider]["url"]]["name"]
            revision = VERIFY.hashlib.sha256("\0".join((kind, namespace, native_id, native_name)).encode()).hexdigest()
            ref = {"tenant_id": "t", "project_id": "q", "source_connection_id": provider + "-connection",
                   "record_type": kind, "record_id": native_id, "record_revision": "observation-sha256:" + revision}
            refs[field] = [ref]
            proofs.append({"paths": ["/configuration/basic/" + field], "source_refs": [ref],
                           "state": "accepted", "method": "connector", "coverage": "complete",
                           "binding_id": provider + "-binding", "binding_generation": 1,
                           "field_map_version": "devlake-profile-v1", "revision_basis": "observation_only",
                           "observed_at": "2026-10-20T00:00:00Z"})
            selection = {"provider": "atlassian-mcp" if provider == "jira" else provider,
                         "kind": kind, "namespace": namespace, "native_id": native_id,
                         "connection_ref": {"kind": "credential" if provider == "jira" else "github_installation",
                                            "id": provider + "-connection"}}
            if provider == "jira":
                selection.update(native_id="7:12", jira_project_id="7", jira_project_key="PLAN",
                                 board_id=12, board_type="scrum", share_with_product=True, product_id="p")
            bindings.append({"id": provider + "-binding", "project_id": "q", "generation": 1,
                             "revision": 1, "status": "healthy",
                             "selection": selection})
        self.responses[self.config["gateway"]["profile_url"]] = {
            "tenant_id": "t", "product_id": "p", "project_id": "q", "revision": 5,
            "configuration": {"basic": refs}, "provenance": proofs}
        self.responses[self.config["gateway"]["bindings_url"]] = {"items": bindings, "next_cursor": None}
        self.calls = []
        self.campaign = {"source_revision": "a" * 40, "definition_revision": "b" * 40,
                         "run_id": "123", "run_attempt": "2",
                         "component_digests": {name: "c" * 64 for name in VERIFY.COMPONENTS}}

    def read(self, url, authorization, hosts, **kwargs):
        self.calls.append(url)
        return self.responses[url], "f" * 64

    def expanded(self):
        selection, _ = provider_fixture("a" * 40, "123", "2")
        examples = {
            "sonarqube": {"component": {"key": "native-sonarqube", "name": "Quality"}},
            "jenkins": {"fullName": "native-jenkins", "name": "native-jenkins", "_class": "hudson.model.FreeStyleProject"},
            "argocd": {"metadata": {"name": "native-argocd", "namespace": "default"},
                       "spec": {"project": "sample"}},
            "gitlab": {"id": "native-gitlab", "name": "Project", "path_with_namespace": "team/project", "namespace": {"id": "12"}},
            "pagerduty": {"service": {"id": "native-pagerduty", "name": "On call"}},
            "linear": {"data": {"team": {"id": "native-linear", "name": "Team"}}},
            "slack": {"ok": True, "channel": {"id": "native-slack", "name": "Updates",
                                                "team_id": "T123"}},
        }
        namespaces = {"argocd": "sample/default", "gitlab": "12", "slack": "T123"}
        from provider_profile_source import DESTINATIONS
        import hashlib
        for provider, current in selection["providers"].items():
            section, field, kind = DESTINATIONS[provider]
            current.update(tenant_id="t", project_id="q", record_type=kind)
            namespace = namespaces.get(provider, "/")
            url = f"https://gateway.invalid/source/{provider}"
            self.config["providers"][provider] = {"url": url, "authorization": "Bearer private-provider",
                                                   "native_id": current["record_id"], "namespace": namespace}
            self.responses[url] = examples[provider]
            native_id, name = self.module.upstream_identity(provider, examples[provider])
            fields = [kind, namespace, str(native_id), name]
            if provider in ("jenkins", "gitlab"):
                fields.append(examples[provider]["fullName" if provider == "jenkins" else "path_with_namespace"])
            current["record_revision"] = "observation-sha256:" + hashlib.sha256("\x00".join(fields).encode()).hexdigest()
            binding_revision = "observation-sha256:" + hashlib.sha256(
                json.dumps(examples[provider], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            ref = {"tenant_id": current["tenant_id"], "project_id": "q",
                   "source_connection_id": current["connection_id"], "record_type": kind,
                   "record_id": current["record_id"], "record_revision": current["record_revision"]}
            profile = self.responses[self.config["gateway"]["profile_url"]]
            profile["configuration"].setdefault(section, {}).setdefault(field, []).append(ref)
            profile["provenance"].append({"paths": [f"/configuration/{section}/{field}"],
                                          "source_refs": [ref], "state": "accepted", "method": "connector",
                                          "coverage": "complete", "binding_id": current["binding_id"]})
            self.responses[self.config["gateway"]["bindings_url"]]["items"].append(
                {"id": current["binding_id"], "project_id": "q", "generation": 1, "revision": 1,
                 "status": "healthy", "source_revision": binding_revision,
                 "selection": {"provider": provider, "kind": kind, "namespace": namespace,
                               "native_id": current["record_id"]}})
        self.responses[self.config["gateway"]["bindings_url"]]["items"].sort(key=lambda binding: binding["id"])
        return selection

    def shared_jira_fixture(self):
        import copy
        from urllib.parse import urlencode

        config = copy.deepcopy(self.config)
        responses = copy.deepcopy(self.responses)
        jira = config["providers"]["jira"]
        board = responses.pop(jira.pop("url"))
        jira.pop("authorization")
        jira["connection_id"] = "jira-connection"
        base = config["gateway"]["profile_url"] + "/jira-context/connections"
        page = base + "/jira-connection/resources?" + urlencode(
            {"kind": "boards", "query": "PLAN", "start_at": 0})
        responses[base] = {"connections": [{"id": "jira-connection", "site_id": "jira.invalid",
                                           "revision": "pin-revision", "connection_method": "service_account"}]}
        responses[page] = {"data": {"startAt": 0, "isLast": True, "values": [board]},
                           "upstream_tool": "listJiraBoards", "retrieved_at_ms": 123456789}
        return config, responses, base, page

    def test_shared_jira_uses_observer_gateway_not_direct_provider_credentials(self):
        config, responses, base, page = self.shared_jira_fixture()
        calls = []

        def observed(url, authorization, hosts):
            calls.append((url, authorization))
            if url == page and len([address for address, _ in calls if address == page]) == 2:
                return {**responses[page], "retrieved_at_ms": 123456790}, "e" * 64
            return responses[url], "f" * 64

        result = self.module.collect_campaign(config, self.campaign, "a" * 40, observed)
        self.assertEqual(result["observations"]["jira"]["native_id_sha256"],
                         VERIFY.hashlib.sha256(b"12").hexdigest())
        self.assertEqual([url for url, _ in calls].count(base), 4)
        self.assertEqual([url for url, _ in calls].count(page), 2)
        self.assertNotIn("https://jira.invalid/rest/agile/1.0/board/12", [url for url, _ in calls])
        self.assertTrue(all(authorization == config["gateway"]["authorization"]
                            for url, authorization in calls if url in (base, page)))
        self.assertNotIn("private", json.dumps(result))

    def test_shared_jira_refuses_changed_connection_pages_and_binding(self):
        import copy

        config, responses, base, page = self.shared_jira_fixture()
        changes = (
            lambda data: data[base].update(connections=[]),
            lambda data: data[base]["connections"][0].update(site_id="foreign"),
            lambda data: data[base]["connections"][0].update(revision=""),
            lambda data: data[base]["connections"][0].update(connection_method="unknown"),
            lambda data: data[base]["connections"].append({"id": "jira-connection", "site_id": "foreign"}),
            lambda data: data[page].update(upstream_tool="searchJiraIssuesUsingJql"),
            lambda data: data[page]["data"].update(startAt=50),
            lambda data: data[page]["data"].update(isLast=False),
            lambda data: data[page]["data"]["values"][0]["location"].update(projectId=8),
            lambda data: data[page]["data"]["values"].append(copy.deepcopy(data[page]["data"]["values"][0])),
            lambda data: data[config["gateway"]["bindings_url"]]["items"][1]["selection"]["connection_ref"].update(id="foreign"),
        )
        for change in changes:
            changed = copy.deepcopy(responses)
            change(changed)
            with self.subTest(change=changes.index(change)), self.assertRaises(ValueError):
                self.module.collect(config, "a" * 40, lambda url, authorization, hosts: (changed[url], "f" * 64))

        calls = []

        def changed_on_confirmation(url, authorization, hosts):
            calls.append(url)
            if url == page and calls.count(page) == 2:
                changed = copy.deepcopy(responses[page])
                changed["data"]["values"][0]["name"] = "Changed"
                return changed, "e" * 64
            return responses[url], "f" * 64

        with self.assertRaisesRegex(ValueError, "changed during collection"):
            self.module.collect(config, "a" * 40, changed_on_confirmation)

    def test_shared_jira_board_pins_adapter_through_bounded_pages(self):
        from urllib.parse import urlencode

        config, responses, base, first = self.shared_jira_fixture()
        board = responses[first]["data"]["values"].pop()
        responses[first]["data"] = {"startAt": 0, "isLast": False,
                                      "values": [{"id": 100 + index} for index in range(50)]}
        second = base + "/jira-connection/resources?" + urlencode(
            {"kind": "boards", "query": "PLAN", "start_at": 50})
        responses[second] = {"data": {"startAt": 50, "isLast": True, "values": [board]},
                             "upstream_tool": "listJiraBoards", "retrieved_at_ms": 123456790}
        source = config["providers"]["jira"]
        gateway = config["gateway"]

        def read(url, authorization, hosts):
            self.assertEqual(authorization, gateway["authorization"])
            return responses[url], "f" * 64

        selected, digest = self.module.shared_jira_board(source, gateway, read, config["allowed_hosts"])
        self.assertEqual(selected, board)
        self.assertEqual(len(digest), 64)
        responses[second]["upstream_tool"] = "jira:boards"
        with self.assertRaisesRegex(ValueError, "adapter changed during pagination"):
            self.module.shared_jira_board(source, gateway, read, config["allowed_hosts"])

    def test_shared_jira_board_refuses_connection_rotation_between_pages(self):
        import copy

        config, responses, base, _ = self.shared_jira_fixture()
        source = config["providers"]["jira"]
        gateway = config["gateway"]
        for change in ("revision", "method", "revoked", "site"):
            reads = []

            def read(url, authorization, hosts, change=change, reads=reads):
                self.assertEqual(authorization, gateway["authorization"])
                reads.append(url)
                if url == base and reads.count(base) == 2:
                    changed = copy.deepcopy(responses[base])
                    if change == "revision":
                        changed["connections"][0]["revision"] = "rotated"
                    elif change == "method":
                        changed["connections"][0]["connection_method"] = "forge_app"
                    elif change == "site":
                        changed["connections"][0]["site_id"] = "other-site"
                    else:
                        changed["connections"] = []
                    return changed, "e" * 64
                return responses[url], "f" * 64

            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "connection"):
                self.module.shared_jira_board(source, gateway, read, config["allowed_hosts"])
            self.assertEqual(reads.count(base), 2)

    def test_shared_jira_board_matches_selected_forge_adapter(self):
        config, responses, base, page = self.shared_jira_fixture()
        responses[base]["connections"][0]["connection_method"] = "forge_app"
        responses[page]["upstream_tool"] = "jira:boards"
        source = config["providers"]["jira"]
        gateway = config["gateway"]

        def read(url, authorization, hosts):
            return responses[url], "f" * 64

        selected, _ = self.module.shared_jira_board(source, gateway, read, config["allowed_hosts"])
        self.assertEqual(selected, responses[page]["data"]["values"][0])
        responses[page]["upstream_tool"] = "listJiraBoards"
        with self.assertRaisesRegex(ValueError, "connection changed during board pagination"):
            self.module.shared_jira_board(source, gateway, read, config["allowed_hosts"])

    def test_two_providers_and_profile_readbacks_produce_only_measurements(self):
        for binding in self.responses[self.config["gateway"]["bindings_url"]]["items"]:
            self.assertNotIn("provider", binding)
        result = self.module.collect(self.config, "a" * 40, self.read)
        self.assertEqual(len(self.calls), 8)
        self.assertEqual(set(result["observations"]), {"github", "jira", "profile"})
        self.assertEqual(result["observations"]["profile"]["revision"], 5)
        self.assertEqual(result["observations"]["profile"]["scope_sha256"],
                         VERIFY.hashlib.sha256(b"p\0q").hexdigest())
        self.assertEqual(len(result["observations"]["profile"]["selected_bindings_sha256"]), 64)
        self.assertNotIn("outcome", json.dumps(result))
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("\"native_id\":", json.dumps(result))

    def test_campaign_measurement_binds_pins_and_refuses_invalid_pins_before_reads(self):
        config, self.responses, _, _ = self.shared_jira_fixture()
        measurement = self.module.collect_campaign(config, self.campaign, "a" * 40, self.read)
        for field, value in self.campaign.items():
            self.assertEqual(measurement[field], value)
        self.assertNotIn("outcome", measurement)
        for field, value in (("run_id", "0"), ("run_attempt", None),
                             ("definition_revision", ""), ("definition_revision", "wrong"),
                             ("component_digests", {}),
                             ("source_revision", "b" * 40)):
            with self.subTest(field=field):
                changed = {**self.campaign, field: value}
                self.calls.clear()
                with self.assertRaisesRegex(ValueError, "pins|required|campaign revision"):
                    self.module.collect_campaign(config, changed, "a" * 40, self.read)
                self.assertEqual(self.calls, [])
        config = {**config, "source_revision": "b" * 40}
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "campaign revision"):
            self.module.collect_campaign(config, self.campaign, "a" * 40, self.read)
        self.assertEqual(self.calls, [])

    def test_campaign_refuses_direct_jira_or_unscoped_observer_before_any_reads(self):
        import copy

        config, _, _, _ = self.shared_jira_fixture()
        for mutation in (
                lambda selection: selection["providers"]["jira"].pop("connection_id"),
                lambda selection: selection["providers"]["jira"].update(url="https://jira.invalid/rest/agile/1.0/board/12"),
                lambda selection: selection["providers"]["jira"].update(authorization="Bearer personal-oauth"),
                lambda selection: selection["providers"]["jira"].update(connection_id="foreign/path"),
                lambda selection: selection["gateway"].update(authorization="Basic operator-secret"),
                lambda selection: selection["gateway"].update(profile_url="https://untrusted.invalid/api/v1/products/p/projects/q"),
                lambda selection: selection["gateway"].update(product_id="foreign"),
        ):
            changed = copy.deepcopy(config)
            mutation(changed)
            self.calls.clear()
            with self.subTest(mutation=mutation), self.assertRaisesRegex(
                    ValueError, "Product-shared Jira connection|shared Jira source"):
                self.module.collect_campaign(changed, self.campaign, "a" * 40, self.read)
            self.assertEqual(self.calls, [])

    def test_binding_pages_are_bounded_unique_and_reread(self):
        import copy
        from urllib.parse import quote

        base = self.config["gateway"]["bindings_url"]
        first = [{"id": f"filler-{index:02}"} for index in range(50)]
        cursor = first[-1]["id"]
        later = base + "?cursor=" + quote(cursor, safe="")
        last = copy.deepcopy(self.responses[base])
        calls = []
        change_later = False

        def paged(url, authorization, hosts):
            calls.append(url)
            if url == base:
                return {"items": copy.deepcopy(first), "next_cursor": cursor}, "e" * 64
            if url == later:
                result = copy.deepcopy(last)
                if change_later and calls.count(later) == 2:
                    result["items"][0]["generation"] += 1
                return result, "d" * 64
            return self.read(url, authorization, hosts)

        result = self.module.collect(self.config, "a" * 40, paged)
        self.assertEqual(calls.count(base), 2)
        self.assertEqual(calls.count(later), 2)
        self.assertEqual(result["observations"]["profile"]["bindings_sha256"],
                         VERIFY.hashlib.sha256(json.dumps(["e" * 64, "d" * 64],
                                                       separators=(",", ":")).encode()).hexdigest())
        self.assertNotIn("filler-", json.dumps(result))
        calls.clear()
        change_later = True
        with self.assertRaisesRegex(ValueError, "changed during collection"):
            self.module.collect(self.config, "a" * 40, paged)
        change_later = False
        last["items"][0]["id"] = cursor
        with self.assertRaisesRegex(ValueError, "readbacks differ"):
            self.module.collect(self.config, "a" * 40, paged)
        last["items"][0]["id"] = self.responses[base]["items"][0]["id"]
        first.pop()
        with self.assertRaisesRegex(ValueError, "bounded binding readback"):
            self.module.collect(self.config, "a" * 40, paged)
        first.append({"id": "filler-49"})
        first[0]["id"] = first[1]["id"]
        with self.assertRaisesRegex(ValueError, "readbacks differ"):
            self.module.collect(self.config, "a" * 40, paged)
        first[0]["id"] = "filler-00"
        first[0]["id"] = "filler-51"
        with self.assertRaisesRegex(ValueError, "readbacks differ"):
            self.module.collect(self.config, "a" * 40, paged)
        first[0]["id"] = "filler-00"
        for invalid_cursor in ("", False, "replayed"):
            with self.subTest(invalid_cursor=invalid_cursor):
                with self.assertRaisesRegex(ValueError, "bounded binding readback"):
                    self.module.collect(self.config, "a" * 40,
                                        lambda url, auth, hosts: (
                                            ({"items": first, "next_cursor": invalid_cursor}, "e" * 64)
                                            if url == base else paged(url, auth, hosts)))

    def test_changed_provider_profile_or_binding_snapshot_refuses_measurement(self):
        import copy

        for url in self.responses:
            for change in ("document", "digest"):
                self.calls.clear()
                def changing(address, authorization, hosts):
                    document, digest = self.read(address, authorization, hosts)
                    if address == url and self.calls.count(url) == 2:
                        if change == "digest":
                            return document, "e" * 64
                        altered = copy.deepcopy(document)
                        altered["revision" if "revision" in altered else "id"] = "changed"
                        return altered, digest
                    return document, digest
                with self.subTest(url=url, change=change), \
                        self.assertRaisesRegex(ValueError, "changed during collection"):
                    self.module.collect(self.config, "a" * 40, changing)

    def test_malformed_and_mismatched_binding_selections_are_rejected(self):
        for binding in self.responses[self.config["gateway"]["bindings_url"]]["items"]:
            selection = binding["selection"]
            missing_provider = {key: value for key, value in selection.items() if key != "provider"}
            for invalid in (None, [], "invalid", {}, missing_provider,
                            {**selection, "provider": "other"},
                            {**selection, "kind": "other"},
                            {**selection, "native_id": "other"}):
                with self.subTest(provider=selection["provider"], selection=invalid):
                    with self.patch.dict(binding, {"provider": selection["provider"], "selection": invalid}):
                        with self.assertRaisesRegex(ValueError, "independent provider, binding and Profile API readbacks differ"):
                            self.module.collect(self.config, "a" * 40, self.read)

    def test_shared_jira_selection_must_match_independent_board_and_product(self):
        import copy

        baseline = copy.deepcopy(self.responses)
        bindings_url = self.config["gateway"]["bindings_url"]
        jira_url = self.config["providers"]["jira"]["url"]
        for field, value in (
                ("native_id", "12"), ("native_id", "7:all"), ("native_id", "8:12"),
                ("jira_project_id", "8"), ("jira_project_key", "FOREIGN"),
                ("board_id", 13), ("board_id", True), ("board_type", "kanban"),
                ("share_with_product", False), ("product_id", "foreign")):
            self.responses = copy.deepcopy(baseline)
            self.responses[bindings_url]["items"][1]["selection"][field] = value
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "readbacks differ"):
                self.module.collect(self.config, "a" * 40, self.read)
        for board_type in ("kanban", None, "unsupported"):
            self.responses = copy.deepcopy(baseline)
            self.responses[jira_url]["type"] = board_type
            with self.subTest(board_type=board_type), self.assertRaisesRegex(
                    ValueError, "source identity differs|readbacks differ"):
                self.module.collect(self.config, "a" * 40, self.read)
        self.responses = baseline

    def test_jira_provider_self_identifies_selected_board(self):
        source = self.responses[self.config["providers"]["jira"]["url"]]
        original = source["self"]
        for reference in (
                "https://jira.invalid/rest/api/3/project/12",
                "https://jira.invalid/rest/agile/1.0/board/13",
                "https://jira.invalid/rest/api/3/issue/12",
                "https://jira.invalid/rest/api/3/project/12?expand=all",
                "https://jira.invalid/rest/api/3/project/12#other",
                "http://jira.invalid/rest/api/3/project/12",
                "https://other.invalid/rest/api/3/project/12",
                "https://user@jira.invalid/rest/api/3/project/12",
        ):
            with self.subTest(reference=reference):
                source["self"] = reference
                with self.assertRaisesRegex(ValueError, "provider source identity differs"):
                    self.module.collect(self.config, "a" * 40, self.read)
        source["self"] = original

    def test_provider_identity_and_saved_connection_are_independently_bound(self):
        import copy

        baseline = copy.deepcopy(self.responses)
        github = self.config["providers"]["github"]["url"]
        jira = self.config["providers"]["jira"]["url"]
        bindings = self.config["gateway"]["bindings_url"]
        for mutate in (
            lambda data: data[github]["owner"].update(id=28),
            lambda data: data[jira]["location"].update(projectId=8),
            lambda data: data[jira]["location"].update(projectKey="FOREIGN"),
            lambda data: data[bindings]["items"][1]["selection"].update(provider="jira"),
            lambda data: data[bindings]["items"][1]["selection"]["connection_ref"].update(kind="github_installation"),
        ):
            self.responses = copy.deepcopy(baseline)
            mutate(self.responses)
            with self.subTest(mutate=mutate), self.assertRaisesRegex(ValueError, "source identity differs|readbacks differ"):
                self.module.collect(self.config, "a" * 40, self.read)
        self.responses = copy.deepcopy(baseline)
        self.responses[bindings]["items"][0]["connection_ref"] = {"id": "forged"}
        self.assertEqual(self.module.collect(self.config, "a" * 40, self.read)["scope"], "live-source-measurement")
        self.responses = baseline

    def test_profile_contract_requires_pinned_binding_generation_and_scope(self):
        binding = self.responses[self.config["gateway"]["bindings_url"]]["items"][0]
        for field, value in (("project_id", "foreign"), ("generation", 0), ("revision", 0), ("id", None)):
            original = binding[field]
            binding[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "readbacks differ"):
                self.module.collect(self.config, "a" * 40, self.read)
            binding[field] = original

    def test_profile_references_must_match_native_bytes_and_selected_connection(self):
        import copy

        baseline = copy.deepcopy(self.responses)
        provider = self.config["providers"]["github"]["url"]
        profile = self.config["gateway"]["profile_url"]
        bindings = self.config["gateway"]["bindings_url"]
        for mutate in (
                lambda data: data[provider]["owner"].update(login="foreign"),
                lambda data: data[provider].update(name="changed-native-name"),
                lambda data: data[profile].update(tenant_id="foreign"),
                lambda data: data[profile]["configuration"]["basic"]["repositories"][0].update(
                    source_connection_id="foreign"),
                lambda data: data[profile]["configuration"]["basic"]["repositories"][0].update(
                    record_revision="observation-sha256:" + "0" * 64),
                lambda data: data[profile]["provenance"][0].update(binding_generation=2),
                lambda data: data[profile]["provenance"][0].update(field_map_version="wrong"),
                lambda data: data[bindings]["items"][0]["selection"].update(namespace="foreign"),
                lambda data: data[bindings]["items"][0]["selection"]["connection_ref"].update(id="foreign"),
                lambda data: data[bindings]["items"][1].update(id="github-binding"),
        ):
            self.responses = copy.deepcopy(baseline)
            mutate(self.responses)
            with self.subTest(mutate=mutate), self.assertRaisesRegex(ValueError, "source|scope|readbacks"):
                self.module.collect(self.config, "a" * 40, self.read)
        self.responses = baseline

    def test_profile_forged_self_consistent_reference_is_rejected(self):
        import copy

        profile = copy.deepcopy(self.responses[self.config["gateway"]["profile_url"]])
        profile["configuration"]["basic"]["repositories"][0]["source_connection_id"] = "foreign"
        profile["provenance"][0]["source_refs"] = copy.deepcopy(profile["configuration"]["basic"]["repositories"])
        self.responses[self.config["gateway"]["profile_url"]] = profile
        with self.assertRaisesRegex(ValueError, "readbacks differ"):
            self.module.collect(self.config, "a" * 40, self.read)

    def test_unhealthy_bindings_are_rejected(self):
        for binding in self.responses[self.config["gateway"]["bindings_url"]]["items"]:
            for status in (None, "degraded", "restricted", "revoked", "unlinked"):
                with self.subTest(provider=binding["selection"]["provider"], status=status):
                    with self.patch.dict(binding, {"status": status}):
                        with self.assertRaisesRegex(ValueError, "independent provider, binding and Profile API readbacks differ"):
                            self.module.collect(self.config, "a" * 40, self.read)

    def test_missing_and_mismatched_sources_never_produce_measurements(self):
        import copy
        for mutation in (lambda config, responses: config["providers"].pop("jira"),
                         lambda config, responses: responses.pop(config["providers"]["jira"]["url"]),
                         lambda config, responses: responses[config["providers"]["github"]["url"]].update(id=99),
                         lambda config, responses: responses.pop(config["gateway"]["profile_url"]),
                         lambda config, responses: responses[config["gateway"]["profile_url"]].update(project_id="other"),
                         lambda config, responses: responses[config["gateway"]["profile_url"]]["provenance"].clear(),
                         lambda config, responses: responses[config["gateway"]["bindings_url"]].update(items=[])):
            config, responses = copy.deepcopy(self.config), copy.deepcopy(self.responses)
            mutation(config, responses)
            def optional_read(url, authorization, hosts):
                if url not in responses:
                    raise ValueError("live source is unavailable")
                return responses[url], "f" * 64
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.module.collect(config, "a" * 40, optional_read)
        with self.assertRaisesRegex(ValueError, "source revision"):
            self.module.collect(self.config, "b" * 40, self.read)

    def test_https_host_and_redirect_guard_precede_readback(self):
        with self.assertRaisesRegex(ValueError, "approved HTTPS"):
            self.module.read_json("http://api.github.com/anything", "Bearer private", ["api.github.com"])
        with self.assertRaisesRegex(ValueError, "approved HTTPS"):
            self.module.read_json("https://other.invalid/anything", "Bearer private", ["api.github.com"])
        with self.assertRaisesRegex(ValueError, "redirected"):
            self.module.NoRedirect().redirect_request(None, None, None, None, None, None)

    def test_command_rejects_missing_private_source_before_writing_artifact(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            config = Path(directory) / "config.json"
            output = Path(directory) / "observation.json"
            manifest.write_text(json.dumps(self.campaign))
            config.write_text(json.dumps(self.shared_jira_fixture()[0]))
            manifest.chmod(0o600)
            config.chmod(0o600)
            with self.patch.object(self.module, "read_json", side_effect=ValueError("live source is unavailable")) as mocked:
                with self.patch("sys.stderr", new_callable=self.io.StringIO) as stderr:
                    result = self.module.main(["--config", str(config), "--manifest", str(manifest),
                                               "--revision", "a" * 40, "--output", str(output)])
            self.assertEqual(result, 1)
            self.assertIn("live source is unavailable", stderr.getvalue())
            self.assertFalse(output.exists())
            mocked.assert_called_once()

    def test_request_uses_no_redirect_and_approved_authorization(self):
        from unittest.mock import Mock
        response = self.io.BytesIO(b'{"id":35,"name":"repo"}')
        response.status = 200
        opener = Mock()
        opener.open.return_value = response
        with self.patch.object(self.module, "build_opener", return_value=opener) as factory:
            document, digest = self.module.read_json(
                self.config["providers"]["github"]["url"], "Bearer private-provider", ["api.github.com"])
        self.assertEqual(document["id"], 35)
        self.assertEqual(len(digest), 64)
        self.assertIsInstance(factory.call_args.args[0], self.module.NoRedirect)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Authorization"), "Bearer private-provider")
        with self.assertRaisesRegex(ValueError, "source access"):
            self.module.read_json("https://api.github.com/anything", "", ["api.github.com"])

    def test_workflow_uploads_only_successful_private_measurement(self):
        workflow = Path(__file__).resolve().parents[4] / ".github" / "workflows" / "devlake-poc-provider-profile.yml"
        contents = workflow.read_text()
        self.assertIn("environment: adp-devlake-campaign", contents)
        self.assertIn("secrets.ADP_DEVLAKE_PROBE_CONFIG", contents)
        self.assertIn("SOURCE_REVISION: ${{ inputs.source_revision }}", contents)
        self.assertIn("--revision \"$SOURCE_REVISION\"", contents)
        self.assertIn("devlake-provider-profile-${{ github.run_id }}-${{ github.run_attempt }}", contents)
        self.assertIn("uses: ./.github/actions/upload-ci-evidence-s3", contents)
        self.assertNotIn("actions/upload-artifact@", contents)
        self.assertIn("if-no-files-found: error", contents)

    def test_command_writes_bounded_private_measurement_not_criterion_receipt(self):
        import tempfile
        shared_config, self.responses, _, _ = self.shared_jira_fixture()
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            config = Path(directory) / "config.json"
            output = Path(directory) / "observation.json"
            manifest.write_text(json.dumps(self.campaign))
            config.write_text(json.dumps(shared_config))
            manifest.chmod(0o600)
            config.chmod(0o600)
            def local_read(url, authorization, hosts):
                self.assertIn(url.split("/")[2], hosts)
                self.assertTrue(authorization.startswith("Bearer "))
                return self.responses[url], "f" * 64
            with self.patch.object(self.module, "read_json", side_effect=local_read) as mocked:
                self.assertEqual(self.module.main(["--config", str(config), "--manifest", str(manifest),
                                                   "--revision", "a" * 40, "--output", str(output)]), 0)
            self.assertEqual(mocked.call_count, 12)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            result = json.loads(output.read_text())
            self.assertEqual(result["scope"], "live-source-measurement")
            for field, value in self.campaign.items():
                self.assertEqual(result[field], value)
            self.assertNotIn("criterion_id", result)
            self.assertNotIn("outcome", result)
            self.assertNotIn("private", output.read_text())

    def test_binding_and_profile_revisions_are_checked_against_their_own_current_reads(self):
        selection = self.expanded()
        listing = self.responses[self.config["gateway"]["bindings_url"]]["items"]
        for provider, current in selection["providers"].items():
            binding = next(item for item in listing if item["id"] == current["binding_id"])
            self.assertNotEqual(binding["source_revision"], current["record_revision"])
            with self.subTest(provider=provider, stale="binding"):
                with self.patch.dict(binding, {"source_revision": current["record_revision"]}):
                    with self.assertRaisesRegex(ValueError, "readbacks differ"):
                        self.module.collect(self.config, "a" * 40, self.read, selection)
            with self.subTest(provider=provider, stale="profile"):
                section, field, _ = self.module.DESTINATIONS[provider]
                references = self.responses[self.config["gateway"]["profile_url"]]["configuration"][section][field]
                reference = next(item for item in references if item.get("source_connection_id") == current["connection_id"])
                with self.patch.dict(current, {"record_revision": binding["source_revision"]}), \
                        self.patch.dict(reference, {"record_revision": binding["source_revision"]}):
                    with self.assertRaisesRegex(ValueError, "readbacks differ"):
                        self.module.collect(self.config, "a" * 40, self.read, selection)
            upstream = self.responses[self.config["providers"][provider]["url"]]
            with self.subTest(provider=provider, stale="provider"):
                changed = {"_class": "org.jenkinsci.plugins.workflow.job.WorkflowJob"} if provider == "jenkins" else {"changed": "new native response"}
                with self.patch.dict(upstream, changed):
                    with self.assertRaisesRegex(ValueError, "readbacks differ"):
                        self.module.collect(self.config, "a" * 40, self.read, selection)
        self.module.collect(self.config, "a" * 40, self.read, selection)

    def test_selected_provider_references_do_not_admit_unpinned_extra_sources(self):
        selection = self.expanded()
        profile = self.responses[self.config["gateway"]["profile_url"]]
        profile["configuration"]["basic"]["repositories"].append({"source_connection_id": "foreign"})
        with self.assertRaisesRegex(ValueError, "readbacks differ"):
            self.module.collect(self.config, "a" * 40, self.read, selection)

    def test_seven_live_sources_and_profile_bindings_match_protected_selection(self):
        selection = self.expanded()
        result = self.module.collect(self.config, "a" * 40, self.read, selection)
        self.assertEqual(set(result["observations"]), set(selection["providers"]) | {"github", "jira", "profile"})
        self.assertEqual(len(self.calls), 15)
        self.assertNotIn("private", json.dumps(result))
        from modules.insights.poc.devlake.provider_evidence import selection_digest
        self.assertEqual(result["provider_selection_digest"], selection_digest(selection, "a" * 40))
        for provider in ("gitlab", "argocd", "slack"):
            with self.subTest(provider=provider):
                source = self.config["providers"][provider]
                original = source["namespace"]
                source["namespace"] = "foreign"
                with self.assertRaisesRegex(ValueError, "namespace|readbacks differ"):
                    self.module.collect(self.config, "a" * 40, self.read, selection)
                source["namespace"] = original
        selection["providers"]["linear"]["binding_revision"] = 2
        with self.assertRaisesRegex(ValueError, "readbacks differ"):
            self.module.collect(self.config, "a" * 40, self.read, selection)

    def test_protected_selection_is_required_before_source_artifact_is_written(self):
        import os
        import tempfile

        selection = self.expanded()
        self.config, self.responses, _, _ = self.shared_jira_fixture()
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            config = Path(directory) / "config.json"
            output = Path(directory) / "observation.json"
            manifest.write_text(json.dumps({**self.campaign, "provider_selection": selection}))
            config.write_text(json.dumps(self.config))
            manifest.chmod(0o600)
            config.chmod(0o600)
            with self.patch.object(self.module, "read_json", side_effect=self.read):
                with self.patch.dict(os.environ, {"ADP_DEVLAKE_PROVIDER_SELECTION": json.dumps(selection)}):
                    self.assertEqual(self.module.main(["--config", str(config), "--manifest", str(manifest),
                                                       "--revision", "a" * 40, "--require-providers",
                                                       "--output", str(output)]), 0)
                self.assertIn("provider_selection_digest", json.loads(output.read_text()))
                output.unlink()
                with self.patch.dict(os.environ, {"ADP_DEVLAKE_PROVIDER_SELECTION": "{}"}), \
                        self.patch("sys.stderr", new_callable=self.io.StringIO):
                    self.assertEqual(self.module.main(["--config", str(config), "--manifest", str(manifest),
                                                       "--revision", "a" * 40, "--require-providers",
                                                       "--output", str(output)]), 1)
                self.assertFalse(output.exists())

    def test_linear_measurement_uses_native_api_key_header(self):
        from unittest.mock import Mock
        response = self.io.BytesIO(b'{"data":{"team":{"id":"team-one","name":"Engineering"}}}')
        response.status = 200
        opener = Mock()
        opener.open.return_value = response
        body = {"query": 'query { team(id: "team-one") { id name } }'}
        with self.patch.object(self.module, "build_opener", return_value=opener):
            self.module.read_json("https://api.linear.app/graphql", "API-KEY fixture-only", ["api.linear.app"], body=body)
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "fixture-only")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data), body)
        with self.assertRaisesRegex(ValueError, "GraphQL"):
            self.module.read_json("https://api.linear.app/graphql", "API-KEY fixture-only", ["api.linear.app"])



class InfrastructureSourceTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch
        self.patch = patch
        source = SOURCE.with_name("infrastructure_source.py")
        sys.path.insert(0, str(source.parent))
        self.addCleanup(lambda: sys.path.remove(str(source.parent)))
        spec = importlib.util.spec_from_file_location("infrastructure_source", source)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.revision = "a" * 40
        self.account = "123456789012"
        self.scope = {"account": self.account, "role": "observer-role", "label": "private-label",
                      "region": "us-east-1", "resource_id": "db-TESTID"}
        self.iam = {**self.scope, "worker_role": "worker-role", "writer_username": "writer",
                    "forbidden_username": "unselected"}
        self.database = {**self.scope, "host": "test.rds.amazonaws.com", "database": "db",
                         "cell": "cell", "username": "reader", "ca_path": "/private/ca.pem"}
        self.config = {"source_revision": self.revision, "iam": self.iam, "database": self.database,
                       "lineage": {**self.scope, "bucket": "private-test", "tenant_id": "example-tenant",
                                   "project_id": "example-project", "dataset_version": "example-dataset-1",
                                   **{kind + "_version": kind + "-version" for kind in
                                      ("pointer", "snapshot", "policy", "quality")}}}

    def test_iam_simulation_requires_exact_role_and_unselected_user_denial(self):
        writer = f"arn:aws:rds-db:us-east-1:{self.account}:dbuser:db-TESTID/writer"
        denied = writer.replace("/writer", "/unselected")
        def aws(label, service, operation, *args):
            self.assertEqual((service, operation), ("iam", "simulate-principal-policy"))
            self.assertEqual(args[-2:], (writer, denied))
            return {"EvaluationResults": [{"EvalActionName": "rds-db:connect", "EvalResourceName": resource,
                                           "EvalDecision": verdict} for resource, verdict in
                                          ((writer, "allowed"), (denied, decision))]}
        with self.patch.object(self.module, "selected_role") as identity:
            for decision in ("implicitDeny", "explicitDeny"):
                self.assertEqual(self.module.iam_policy(self.iam, aws)["scope"], "policy-simulation-only")
            decision = "allowed"
            with self.assertRaisesRegex(ValueError, "did not deny"):
                self.module.iam_policy(self.iam, aws)
            identity.assert_called()
        with self.assertRaisesRegex(ValueError, "exact role"):
            self.module.selected_role(self.account, "observer-role", "private-label",
                                      lambda *args: json.dumps({"Account": self.account,
                                          "Arn": f"arn:aws:sts::{self.account}:assumed-role/other/fixture"}))

    def test_versioned_lineage_validates_real_dependency_closure_and_missing_objects(self):
        from modules.insights.tests.test_results_read import fixture, shared_policy
        import hashlib
        snapshot = fixture()
        policy = shared_policy(snapshot)
        quality = {"dataset_version": snapshot["dataset_version"], "coverage": "complete",
                   "cost_basis": "actual_charge", "source_scope": "source-policy",
                   "evidence_scope": "evidence-policy"}
        digest = lambda document: hashlib.sha256(json.dumps(document, sort_keys=True).encode()).hexdigest()
        pointer = {"schema_version": "results-publication/1.0", "dataset_version": snapshot["dataset_version"],
                   "snapshot_sha256": digest(snapshot), "policy_sha256": digest(policy),
                   "quality_sha256": digest(quality)}
        objects = {"published.json": pointer, "/snapshots/": snapshot,
                   "/policies/": policy, "/quality/": quality}
        def read(config, key, version, limit):
            self.assertTrue(version.endswith("-version"))
            document = next((value for suffix, value in objects.items() if suffix in key), None)
            if document is None:
                raise ValueError("lineage object missing")
            return document, digest(document)
        with self.patch.object(self.module, "selected_role"):
            observed = self.module.lineage(self.config["lineage"], read)
            self.assertGreater(observed["dependency_count"], 0)
            del objects["/policies/"]
            with self.assertRaisesRegex(ValueError, "lineage object missing"):
                self.module.lineage(self.config["lineage"], read)
            objects["/policies/"] = {**policy, "envelopes": []}
            with self.assertRaisesRegex(ValueError, "digest differs"):
                self.module.lineage(self.config["lineage"], read)
        with self.assertRaisesRegex(ValueError, "versioned lineage"):
            self.module.lineage({"bucket": "private-test"}, read)

    def test_finalized_cli_writes_separate_incomplete_criterion_receipt(self):
        mapping = SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
        manifest = {"source_revision": self.revision, "definition_revision": "b" * 40,
                    "run_id": "123", "run_attempt": "1",
                    "component_digests": {name: "c" * 64 for name in VERIFY.COMPONENTS},
                    "acceptance_mapping_sha256": hashlib.sha256(mapping.read_bytes()).hexdigest()}
        measurement = {"scope": "live-source-measurement", "source_revision": self.revision,
                       "phase": "finalized", "observed_at": "2026-11-02T00:00:00+00:00",
                       "observations": {"cleanup": {"scope": "registered-artifacts-only",
                                                    "states": {"api": "absent"}}}}
        with tempfile.TemporaryDirectory() as directory:
            observation = Path(directory) / "observation.json"
            criterion = Path(directory) / "criterion.json"
            args = ["--config", str(Path(directory) / "config.json"), "--manifest",
                    str(Path(directory) / "manifest.json"), "--revision", self.revision,
                    "--phase", "finalized", "--output", str(observation),
                    "--criterion-output", str(criterion)]
            with self.patch.object(self.module, "private_json", side_effect=[manifest, {}]), \
                    self.patch.object(self.module, "collect", return_value=measurement):
                self.assertEqual(self.module.main(args), 0)
            self.assertEqual(json.loads(observation.read_text()), measurement)
            self.assertEqual(json.loads(criterion.read_text())["outcome"], "not-run")
            self.assertNotEqual(observation.read_bytes(), criterion.read_bytes())
            for phase, destination in (("active", criterion), ("finalized", observation)):
                with self.subTest(phase=phase), self.patch.object(
                        self.module, "private_json", return_value=manifest), self.patch.object(
                        self.module, "collect") as collect:
                    self.assertEqual(self.module.main([
                        *args[:args.index("--phase")], "--phase", phase,
                        "--output", str(destination),
                        "--criterion-output", str(destination)]), 1)
                    collect.assert_not_called()

    def test_cleanup_is_read_only_and_rejects_missing_or_incomplete_terminal_state(self):
        artifact = {"state": "cleaned", "receipt": {"outcome": "absent"}, "digest": "sha256:" + "b" * 64,
                    "repository_uri": "123456789012.dkr.ecr.us-east-1.amazonaws.com/devlake-poc/api",
                    "tag": self.revision + "-api"}
        record = {"finalizer_revision": self.revision, "finalization_requested": {"reason": "failure"},
                  "finalization_complete": {"at": "2026-11-01T00:00:00Z"}, "artifacts": {"api": artifact}}
        def read(role, allow_expired=False):
            self.assertEqual((role, allow_expired), ("finalizer", True))
            return (("devlake-" + self.revision, "table", "123456789012", "us-east-1"), None, record)
        self.assertEqual(self.module.finalized_cleanup(self.revision, read, lambda *args: None),
                         {"scope": "registered-artifacts-only", "states": {"api": "absent"},
                          "pilot_id": "devlake-" + self.revision,
                          "account_id": "123456789012", "region": "us-east-1",
                          "owned_inventory": {"scope": "independently-read-owned-inventory",
                                              "artifacts": {"api": {"repository_uri": artifact["repository_uri"],
                                                                    "tag": artifact["tag"], "digest": artifact["digest"],
                                                                    "state": "absent"}},
                                              "optional_resources": [], "tool_resources": []}})
        for change in (lambda item: item.pop("finalization_complete"),
                       lambda item: item.update(optional_resources={"worker": "pending"}),
                       lambda item: item["artifacts"]["api"].update(state="accepted")):
            import copy
            record = copy.deepcopy(record)
            change(record)
            with self.assertRaisesRegex(ValueError, "cleanup|artifact"):
                self.module.finalized_cleanup(self.revision, read, lambda *args: "sha256:" + "b" * 64)

    def test_active_phase_requires_every_source_and_private_output(self):
        with self.patch.object(self.module, "iam_policy", return_value={"scope": "policy-simulation-only"}), \
                self.patch.object(self.module.migration_receipt, "verify_migrated", return_value="f" * 64), \
                self.patch.object(self.module, "lineage", return_value={"dependency_count": 2}), \
                self.patch.object(self.module, "finalized_cleanup", return_value={"states": {"api": "absent"}}):
            active = self.module.collect(self.config, self.revision, "active")
            self.assertEqual(set(active["observations"]), {"iam", "database", "lineage"})
            self.assertNotIn("outcome", active)
            self.assertEqual(set(self.module.collect(self.config, self.revision, "finalized")["observations"]),
                             {"cleanup"})
            import copy
            absent = copy.deepcopy(self.config)
            absent.pop("database")
            with self.assertRaisesRegex(ValueError, "live database"):
                self.module.collect(absent, self.revision, "active")
            absent = copy.deepcopy(self.config)
            absent["iam"]["resource_id"] = "db-OTHER"
            with self.assertRaisesRegex(ValueError, "pins differ"):
                self.module.collect(absent, self.revision, "active")
            with self.assertRaisesRegex(ValueError, "source revision"):
                self.module.collect(self.config, "b" * 40, "active")

    def test_workflow_uses_separate_protected_phases_and_attempt_artifact(self):
        workflow = SOURCE.parents[4] / ".github/workflows/devlake-poc-infrastructure-source.yml"
        text = workflow.read_text()
        self.assertIn("adp-devlake-finalizer", text)
        self.assertIn("adp-devlake-campaign", text)
        self.assertIn("secrets.ADP_DEVLAKE_SOURCE_CONFIG", text)
        self.assertIn("SOURCE_REVISION: ${{ inputs.source_revision }}", text)
        self.assertIn('--revision "$SOURCE_REVISION"', text)
        self.assertIn("uses: ./.github/actions/upload-ci-evidence-s3\n        if: inputs.phase == 'active'", text)
        self.assertIn("devlake-infrastructure-active-${{ github.run_id }}-${{ github.run_attempt }}", text)
        self.assertIn("uses: actions/upload-artifact@v4\n        if: inputs.phase == 'finalized'", text)
        self.assertIn("devlake-infrastructure-finalized-${{ github.run_id }}-${{ github.run_attempt }}", text)
        self.assertIn("if-no-files-found: error", text)

    def test_versioned_s3_reader_refuses_missing_or_mismatched_objects(self):
        import hashlib
        raw = b'{"dataset_version":"example-dataset-1"}'
        document = json.loads(raw)
        calls = []
        def broker(label, *args):
            self.assertEqual(label, "private-label")
            calls.append(args)
            if args[2] == "head-object":
                return json.dumps({"VersionId": "selected-version", "ContentLength": len(raw)})
            self.assertEqual(args[2], "get-object")
            Path(args[-3]).write_bytes(raw)
            return json.dumps({"VersionId": "selected-version"})
        config = self.config["lineage"]
        self.assertEqual(self.module.s3_document(config, "results/v1/example/a.json", "selected-version",
                                                 4096, broker), (document, hashlib.sha256(raw).hexdigest()))
        self.assertEqual([call[2] for call in calls], ["head-object", "get-object"])
        self.assertTrue(all("--version-id" in call for call in calls))
        with self.assertRaisesRegex(ValueError, "version IDs"):
            self.module.s3_document(config, "results/v1/example/a.json", "latest", 4096, broker)
        with self.assertRaisesRegex(ValueError, "version or size"):
            self.module.s3_document(config, "results/v1/example/a.json", "selected-version", 1, broker)

    def test_cli_refuses_missing_live_sources_before_upload(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            config = Path(directory) / "config.json"
            output = Path(directory) / "observation.json"
            manifest.write_text(json.dumps({"source_revision": self.revision}))
            config.write_text(json.dumps(self.config))
            manifest.chmod(0o600)
            config.chmod(0o600)
            with self.patch.object(self.module, "iam_policy", side_effect=ValueError("IAM source denied")):
                with self.patch("sys.stderr", new_callable=__import__("io").StringIO) as stderr:
                    result = self.module.main(["--config", str(config), "--manifest", str(manifest),
                                               "--revision", self.revision, "--phase", "active",
                                               "--output", str(output)])
            self.assertEqual(result, 1)
            self.assertIn("IAM source denied", stderr.getvalue())
            self.assertFalse(output.exists())

class CampaignAuthorityTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE.parent))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE.parent)))
        spec = importlib.util.spec_from_file_location("authority_job", SOURCE.with_name("authority_job.py"))
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.target = {"connection_id": "owned", "resource_kind": "fixture", "resource_id": "fixture-one",
                       "account_id": "000000000000", "region": "us-east-1"}
        self.config = {"gateway_url": "https://gateway.example.invalid/api/orchestration/operations-release-job/target",
                       "allowed_hosts": ["gateway.example.invalid"], "oidc_hosts": ["oidc.example.invalid"],
                       "role_arn": "arn:aws:iam::000000000000:role/observer",
                       "mutation_role_arn": "arn:aws:iam::000000000000:role/mutator", "target": self.target,
                       "source_revision": "b" * 40, "definition_revision": "c" * 40}
        self.context = {"GITHUB_SHA": "a" * 40, "GITHUB_WORKFLOW_SHA": "a" * 40,
                        "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": "aws-e/adp",
                        "ADP_CORRELATION": "orch:00000000-0000-4000-8000-000000000001",
                        "ADP_SOURCE_REVISION": "b" * 40, "ADP_DEFINITION_REVISION": "c" * 40,
                        "ADP_CONTRACT_DIGEST": "c" * 64,
                        "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example.invalid/token",
                        "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "temporary-request-token"}

    def test_bound_job_requests_fresh_oidc_and_checks_exact_target(self):
        calls = []
        def request(url, headers, body=None):
            calls.append((url, headers, body))
            if body is None:
                return {"value": "fresh-oidc-token"}
            payload = json.loads(body)
            return {"authorized": True, "target": self.target,
                    "source_revision": payload["source_revision"], "contract_digest": payload["contract_digest"],
                    "run_id": "123", "run_attempt": "1"}
        proof = self.module.authorize(self.config, self.context, request)
        self.assertEqual(proof["request"]["workflow"], "devlake-poc-qualify.yml")
        self.assertEqual(proof["request"]["dispatch_revision"], self.context["GITHUB_WORKFLOW_SHA"])
        self.assertEqual(proof["response"]["target"], self.target)
        self.assertIn("audience=adp-operations-release-job-v1", calls[0][0])
        self.assertTrue(calls[1][0].endswith("/api/orchestration/operations-release-job/target"))
        self.assertEqual(calls[1][1]["Authorization"], "Bearer fresh-oidc-token")
        self.assertNotIn("fresh-oidc-token", json.dumps(proof))
        public = self.module.public_receipt(proof)
        self.assertNotIn("fixture-one", json.dumps(public))
        self.assertNotIn("000000000000", json.dumps(public))
        self.assertNotIn(proof["request"]["correlation"], json.dumps(public))

    def test_admitted_second_attempt_and_distinct_accepted_pins(self):
        context = {**self.context, "GITHUB_RUN_ATTEMPT": "2"}
        def request(_url, _headers, body=None):
            if body is None:
                return {"value": "fresh-oidc-token"}
            payload = json.loads(body)
            self.assertEqual((payload["source_revision"], payload["dispatch_revision"]),
                             ("b" * 40, "a" * 40))
            return {"authorized": True, "target": self.target,
                    "source_revision": payload["source_revision"],
                    "contract_digest": payload["contract_digest"],
                    "run_id": "123", "run_attempt": "2"}
        self.assertEqual(self.module.authorize(self.config, context, request)["run_attempt"], "2")
        with self.assertRaisesRegex(ValueError, "pins differ"):
            self.module.authorize({**self.config, "definition_revision": "f" * 40}, context, self.fail)

    def test_denied_foreign_or_stale_target_never_yields_receipt(self):
        response = {"authorized": True, "target": self.target, "source_revision": "b" * 40,
                    "contract_digest": "c" * 64, "run_id": "123", "run_attempt": "1"}
        for field, value in (("authorized", False), ("target", {**self.target, "resource_id": "other"}),
                             ("source_revision", "d" * 40), ("contract_digest", "d" * 64),
                             ("run_id", "456"), ("run_attempt", "2")):
            def request(_url, _headers, body=None):
                return {"value": "fresh-oidc-token"} if body is None else {**response, field: value}
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "differs"):
                self.module.authorize(self.config, self.context, request)

    def test_mismatched_pins_and_config_fail_before_oidc(self):
        for field, value in (("GITHUB_SHA", "d" * 40), ("GITHUB_RUN_ATTEMPT", "0"),
                             ("ADP_SOURCE_REVISION", "unknown"), ("ADP_DEFINITION_REVISION", "e" * 40),
                             ("ADP_CONTRACT_DIGEST", "bad"), ("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.module.authorize(self.config, {**self.context, field: value}, self.fail)
        for field, value in (("role_arn", ""), ("target", {}), ("allowed_hosts", []),
                             ("oidc_hosts", []), ("gateway_url", "http://gateway.example.invalid/target")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.module.authorize({**self.config, field: value}, self.context, self.fail)

    def test_gateway_denial_revocation_and_unavailable_response_are_redacted(self):
        from unittest.mock import patch
        from urllib.error import HTTPError, URLError
        url = self.config["gateway_url"]
        for failure in (HTTPError(url, 401, "revoked bearer secret-marker", {}, None),
                        HTTPError(url, 403, "foreign bearer secret-marker", {}, None),
                        URLError("expired bearer secret-marker"), TimeoutError("secret-marker")):
            with self.subTest(reason=type(failure).__name__, detail=str(failure)), \
                    patch.object(self.module, "build_opener") as opener:
                opener.return_value.open.side_effect = failure
                with self.assertRaisesRegex(ValueError, "unavailable or refused") as caught:
                    self.module._json_request(url, {"Authorization": "Bearer secret-marker"}, b"{}")
                self.assertNotIn("secret-marker", str(caught.exception))
        with patch.object(self.module, "build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.status = 403
            with self.assertRaisesRegex(ValueError, "endpoint refused"):
                self.module._json_request(url, {"Authorization": "Bearer secret-marker"}, b"{}")

    def test_oidc_refusal_does_not_call_target_or_emit_private_artifact(self):
        for oidc in ({}, {"value": ""}, {"value": "expired token"}):
            calls = []
            def request(url, _headers, body=None):
                calls.append((url, body))
                return oidc
            with self.subTest(oidc=oidc), self.assertRaisesRegex(ValueError, "OIDC assertion"):
                self.module.authorize(self.config, self.context, request)
            self.assertEqual(len(calls), 1)

    def test_cli_does_not_echo_authority_error_or_write_artifacts(self):
        import io
        import tempfile
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory) / "private.json"
            public = Path(directory) / "observation.json"
            stderr = io.StringIO()
            with patch.object(self.module, "private_json", return_value=self.config), \
                    patch.object(self.module, "authorize", side_effect=ValueError("revoked token-secret")), \
                    patch("sys.stderr", stderr):
                status = self.module.main(["--config", "/private/config.json",
                                           "--output", str(private), "--public-output", str(public)])
            self.assertEqual(status, 1)
            self.assertIn("FAIL campaign authority", stderr.getvalue())
            self.assertNotIn("token-secret", stderr.getvalue())
            self.assertFalse(private.exists())
            self.assertFalse(public.exists())



class NativeSourceTests(unittest.TestCase):
    def setUp(self):
        import copy
        import sys
        source = SOURCE.with_name("native_source.py")
        sys.path.insert(0, str(source.parent))
        self.addCleanup(lambda: sys.path.remove(str(source.parent)))
        spec = importlib.util.spec_from_file_location("native_source", source)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        self.copy = copy.deepcopy
        self.flow_id = "00000000-0000-4000-8000-000000000001"
        self.node_id = "00000000-0000-4000-8000-000000000002"
        self.gateway = {"url": "https://gateway.example.invalid", "allowed_hosts": ["gateway.example.invalid"],
                        "authorization": "Bearer example-test-only", "flow_id": self.flow_id,
                        "node_id": self.node_id, "node_cycle": 1, "node_attempts": 2,
                        "plan_version": 3, "plan_hash": "c" * 64, "decision_id": "approved-decision",
                        "window_started_at": "2026-10-01T00:00:00+00:00",
                        "window_ended_at": "2026-10-03T00:00:00+00:00"}
        self.pins = {"run_id": "123", "run_attempt": "2", "source_revision": "a" * 40,
                     "definition_revision": "b" * 40, "dispatch_revision": "c" * 40,
                     "component_digests": {component: "c" * 64 for component in VERIFY.COMPONENTS}}

    def action(self, identifier, status="succeeded", receipt="receipt"):
        return {"id": identifier, "operation_key": "operation:" + identifier,
                "status": status, "attempt": 1, "resolved": status in ("succeeded", "failed"),
                "receipt_ref": receipt}

    def test_dispatch_with_null_receipt_needs_matching_independent_provider_run(self):
        correlation = "owned-fixture-attempt"
        dispatch = {**self.action("dispatch", receipt=None), "kind": "delivery_workflow_dispatch",
                    "operation_key": "delivery-dispatch:" + "a" * 40 + ":initial",
                    "created_at": "2026-11-01T00:00:30+00:00",
                    "dispatch_correlation_sha256": hashlib.sha256(correlation.encode()).hexdigest()}
        config = {"provider_dispatch": {
            "repository_id": 123, "source_revision": "a" * 40, "dispatch_revision": "b" * 40,
            "workflow": ".github/workflows/release.yml", "branch": "main",
            "window_started_at": "2026-11-01T00:00:00+00:00",
            "window_ended_at": "2026-11-03T00:00:00+00:00"}}
        run = {"id": 456, "run_attempt": 1, "status": "completed", "conclusion": "success",
               "display_title": "ADP deployment " + correlation, "event": "workflow_dispatch",
               "path": ".github/workflows/release.yml@refs/heads/main", "head_sha": "b" * 40,
               "head_branch": "main", "repository": {"id": 123},
               "created_at": "2026-11-01T00:01:00+00:00"}
        listing = {"total_count": 1, "workflow_runs": [run]}
        requests = []
        def read(path):
            requests.append(path)
            return self.copy(listing), "c" * 64
        measurement, verified = self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch)], read)
        self.assertEqual(verified, {"dispatch"})
        self.assertEqual((measurement["matched_count"], measurement["verified_count"]), (1, 1))
        self.assertEqual(len(requests), 1)
        self.assertIn("/actions/workflows/release.yml/runs?event=workflow_dispatch", requests[0])
        self.assertNotIn(correlation, json.dumps(measurement))

        replayed = {**dispatch, "id": "dispatch-replayed"}
        with self.assertRaisesRegex(ValueError, "run was reused"):
            self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch),
                                                      ("execution-2", self.node_id, 1, replayed)], read)

        for key, value, message in (("head_sha", "d" * 40, "differs"),
                                    ("repository", {"id": 999}, "differs"),
                                    ("run_attempt", 0, "differs"),
                                    ("created_at", "2026-10-01T00:00:00+00:00", "differs")):
            previous = run[key]
            run[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, message):
                self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch)], read)
            run[key] = previous
        run["run_attempt"] = 2
        self.assertEqual(self.module.dispatch_observation(
            config, [("execution-1", self.node_id, 1, dispatch)], read)[0]["verified_count"], 1)
        dispatch["operation_key"] = "delivery-dispatch:" + "a" * 40 + ":rerun:456:1"
        self.assertEqual(self.module.dispatch_observation(
            config, [("execution-1", self.node_id, 1, dispatch)], read)[0]["verified_count"], 1)
        run["run_attempt"] = 3
        with self.assertRaisesRegex(ValueError, "differs"):
            self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch)], read)
        dispatch["operation_key"] = "delivery-dispatch:" + "a" * 40 + ":initial"
        run["run_attempt"] = 1
        dispatch["created_at"] = "2026-11-02T00:00:00+00:00"
        with self.assertRaisesRegex(ValueError, "differs"):
            self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch)], read)
        dispatch["created_at"] = "2026-11-01T00:00:30+00:00"
        for status, conclusion in (("queued", None), ("completed", "failure")):
            previous = run["status"], run["conclusion"]
            run["status"], run["conclusion"] = status, conclusion
            measured, verified = self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch)], read)
            self.assertEqual((measured["matched_count"], measured["verified_count"], verified), (1, 0, set()))
            run["status"], run["conclusion"] = previous
        listing["total_count"] = 2
        with self.assertRaisesRegex(ValueError, "listing is incomplete"):
            self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch)], read)
        listing["total_count"] = 1
        dispatch["dispatch_correlation_sha256"] = "d" * 64
        measured, verified = self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch)], read)
        self.assertEqual((measured["matched_count"], verified), (0, set()))
        dispatch.pop("dispatch_correlation_sha256")
        with self.assertRaisesRegex(ValueError, "no bound provider correlation"):
            self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch)], read)

    def test_multi_page_dispatch_listing_rechecks_every_page_before_correlation(self):
        correlation = "owned-fixture-attempt"
        dispatch = {**self.action("dispatch", receipt=None),
                    "operation_key": "delivery-dispatch:" + "a" * 40 + ":initial",
                    "created_at": "2026-11-01T00:00:30+00:00",
                    "dispatch_correlation_sha256": hashlib.sha256(correlation.encode()).hexdigest()}
        config = {"provider_dispatch": {
            "repository_id": 123, "source_revision": "a" * 40, "dispatch_revision": "b" * 40,
            "workflow": ".github/workflows/release.yml", "branch": "main",
            "window_started_at": "2026-11-01T00:00:00+00:00",
            "window_ended_at": "2026-11-03T00:00:00+00:00"}}
        matched = {"id": 1, "run_attempt": 1, "status": "completed", "conclusion": "success",
                   "display_title": "ADP deployment " + correlation, "event": "workflow_dispatch",
                   "path": ".github/workflows/release.yml@refs/heads/main", "head_sha": "b" * 40,
                   "head_branch": "main", "repository": {"id": 123},
                   "created_at": "2026-11-01T00:01:00+00:00"}
        runs = [matched] + [{"id": identifier} for identifier in range(2, 102)]
        requests = []
        change_last_page = False

        def read(path):
            requests.append(path)
            page_number = int(path.rsplit("&page=", 1)[1])
            rows = self.copy(runs[(page_number - 1) * 100:page_number * 100])
            if change_last_page and len(requests) == 4:
                rows[0]["id"] = 102
            return {"total_count": len(runs), "workflow_runs": rows}, "c" * 64

        measured, verified = self.module.dispatch_observation(
            config, [("execution-1", self.node_id, 1, dispatch)], read)
        self.assertEqual((measured["matched_count"], measured["verified_count"], verified), (1, 1, {"dispatch"}))
        self.assertEqual([path.rsplit("&page=", 1)[1] for path in requests], ["1", "2", "1", "2"])
        requests.clear()
        change_last_page = True
        with self.assertRaisesRegex(ValueError, "listing changed during readback"):
            self.module.dispatch_observation(config, [("execution-1", self.node_id, 1, dispatch)], read)
        self.assertEqual([path.rsplit("&page=", 1)[1] for path in requests], ["1", "2", "1", "2"])

    def test_native_gateway_reads_selected_plan_execution_and_recovery_snapshots(self):
        documents = {
            "/plans": [{"version": 3, "plan_hash": "c" * 64,
                        "accepted_by_decision_id": "approved-decision", "superseded_at": None,
                        "plan_document": {"flow_slug": "fixture-flow", "intent_ref": "8887",
                                          "origin_ref": {"issue_number": 8887},
                                          "nodes": [{"issue_ref": "8888", "repository_identity": "aws-e/adp",
                                                     "requirement_revision": "e" * 64}],
                                          "acceptance_mapping": {"source_revision": "a" * 40,
                                                                 "mapping_sha256": "f" * 64}}}],
            "/execution?limit=200&offset=0": {"flow_id": self.flow_id, "legacy": False, "offset": 0,
                                                 "total": 1, "executions": [
                                                     {"id": "execution-1", "node_id": self.node_id, "cycle": 1,
                                                      "action_overflow": False, "actions": [
                                                          self.action("action-1")]}]},
            "/recovery?flow_id=" + self.flow_id: {"contract": "node-recovery-v1",
                                                       "flow_id": self.flow_id, "node_id": self.node_id,
                                                       "attempts": 2, "revision": "d" * 64},
            "/human-decisions?started_at=2026-10-01T00%3A00%3A00%2B00%3A00&ended_at=2026-10-03T00%3A00%3A00%2B00%3A00": {
                "scope": "human-decision-ledger-v1", "flow_id": self.flow_id,
                "started_at": self.gateway["window_started_at"], "ended_at": self.gateway["window_ended_at"],
                "complete": True, "decisions": []},
        }
        seen = []
        def read(url, authorization, allowed_hosts):
            self.assertEqual((authorization, allowed_hosts),
                             ("Bearer example-test-only", ["gateway.example.invalid"]))
            seen.append(url)
            for suffix, document in documents.items():
                if url.endswith(suffix):
                    return document, "e" * 64
            self.fail("unexpected native gateway endpoint")
        result = self.module.flow_observation(self.gateway, read)
        self.assertEqual((result["observed_action_count"], result["unresolved_action_count"]), (1, 0))
        self.assertEqual(len(seen), 6)
        self.assertEqual(result["accepted_plan_document_sha256"], hashlib.sha256(json.dumps(
            documents["/plans"][0]["plan_document"], sort_keys=True, separators=(",", ":")).encode()).hexdigest())
        bound = {**self.gateway, "requirements": [{"issue_number": 8888, "body_sha256": "e" * 64}]}
        self.assertEqual(self.module.flow_observation(bound, read)["accepted_requirements_sha256"],
                         hashlib.sha256(json.dumps([(8888, "e" * 64)], separators=(",", ":")).encode()).hexdigest())
        with self.assertRaisesRegex(ValueError, "requirement revision"):
            self.module.flow_observation({**bound, "requirements": [{"issue_number": 8888,
                                                                     "body_sha256": "f" * 64}]}, read)
        selection = {"source_revision": "a" * 40, "mapping_sha256": "f" * 64}
        self.assertEqual(self.module.flow_observation({**bound, "acceptance_mapping": selection}, read)[
            "accepted_mapping_sha256"], hashlib.sha256(json.dumps(
                selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
        with self.assertRaisesRegex(ValueError, "acceptance mapping differs"):
            self.module.flow_observation({**bound, "acceptance_mapping": {**selection, "mapping_sha256": "e" * 64}}, read)
        documents["/plans"][0]["plan_document"]["intent_ref"] = "foreign"
        with self.assertRaisesRegex(ValueError, "acceptance mapping differs"):
            self.module.flow_observation({**bound, "acceptance_mapping": selection}, read)
        documents["/plans"][0]["plan_document"]["intent_ref"] = "8887"
        self.assertEqual(result["human_decisions"]["decision_count"], 0)
        self.assertEqual(result["flow_unresolved_action_count"], 0)
        self.assertEqual(result["flow_unresolved_actions_sha256"], hashlib.sha256(b"[]").hexdigest())
        self.assertEqual(result["flow_unverified_success_count"], 1)
        self.assertEqual(result["flow_unverified_successes_sha256"], hashlib.sha256(json.dumps(
            [("execution-1", self.node_id, 1, "action-1", "operation:action-1", 1, "receipt")],
            separators=(",", ":")).encode()).hexdigest())
        self.assertNotIn("authority_snapshot_valid", result)
        plans_read = 0
        def changed_plan(url, authorization, allowed_hosts):
            nonlocal plans_read
            response, digest = read(url, authorization, allowed_hosts)
            if url.endswith("/plans"):
                plans_read += 1
                if plans_read == 2:
                    response = self.copy(response)
                    response[0]["plan_document"]["origin_ref"]["issue_number"] = 9999
            return response, digest
        with self.assertRaisesRegex(ValueError, "plan changed during readback"):
            self.module.flow_observation(self.gateway, changed_plan)
        self.assertEqual(plans_read, 2)
        plan_document = documents["/plans"][0].pop("plan_document")
        with self.assertRaisesRegex(ValueError, "plan document is missing"):
            self.module.flow_observation(self.gateway, read)
        documents["/plans"][0]["plan_document"] = plan_document
        documents["/execution?limit=200&offset=0"]["executions"][0]["actions"][0] = {
            **self.action("action-1", receipt=None), "kind": "delivery_workflow_dispatch"}
        with self.assertRaisesRegex(ValueError, "selected provider dispatch readback is missing"):
            self.module.flow_observation(self.gateway, read)
        self.assertEqual(self.module.flow_observation(
            self.gateway, read, lambda *_: ({"matched_count": 0, "verified_count": 0}, set()))[
                "flow_unresolved_action_count"], 1)
        def provider(_config, dispatches):
            self.assertEqual(len(dispatches), 1)
            return {"matched_count": 1, "verified_count": 1}, {"action-1"}
        self.assertEqual(self.module.flow_observation(self.gateway, read, provider)["flow_unresolved_action_count"], 0)
        self.assertEqual(self.module.flow_observation(self.gateway, read, provider)["flow_unverified_success_count"], 0)
        documents["/execution?limit=200&offset=0"]["executions"][0]["actions"][0] = self.action("action-1")
        documents["/execution?limit=200&offset=0"]["executions"].append({
            "id": "execution-2", "node_id": "00000000-0000-4000-8000-000000000003", "cycle": 1,
            "action_overflow": False, "actions": [self.action("action-2", "dispatched", None)]})
        documents["/execution?limit=200&offset=0"]["total"] = 2
        pending = self.module.flow_observation(self.gateway, read)
        self.assertEqual(pending["flow_unresolved_action_count"], 1)
        expected = [("execution-2", "00000000-0000-4000-8000-000000000003", 1,
                     "action-2", "operation:action-2", 1, "dispatched", None)]
        self.assertEqual(pending["flow_unresolved_actions_sha256"], hashlib.sha256(
            json.dumps(expected, separators=(",", ":")).encode()).hexdigest())
        documents["/execution?limit=200&offset=0"]["executions"][1]["actions"][0] = self.action(
            "action-2", "succeeded", "workflow-dispatch/correlation")
        self.assertEqual(self.module.flow_observation(self.gateway, read)["flow_unresolved_action_count"], 1)
        documents["/execution?limit=200&offset=0"]["executions"][1]["actions"][0] = self.action(
            "action-2", "succeeded", "github/actions/runs/123")
        self.assertEqual(self.module.flow_observation(self.gateway, read)["flow_unresolved_action_count"], 1)
        documents["/execution?limit=200&offset=0"]["executions"][1]["actions"][0] = self.action(
            "action-2", "succeeded", "local/receipt")
        self.assertEqual(self.module.flow_observation(self.gateway, read)["flow_unresolved_action_count"], 0)
        self.assertEqual(self.module.flow_observation(self.gateway, read)["flow_unverified_success_count"], 2)
        documents["/execution?limit=200&offset=0"]["executions"][1]["actions"][0] = self.action(
            "action-2", "failed", "github/actions/runs/123")
        self.assertEqual(self.module.flow_observation(self.gateway, read)["flow_unresolved_action_count"], 1)
        documents["/execution?limit=200&offset=0"]["executions"][1]["actions"][0] = self.action(
            "action-2", "dispatched", None)
        documents["/execution?limit=200&offset=0"]["executions"][1]["action_overflow"] = True
        with self.assertRaisesRegex(ValueError, "truncated"):
            self.module.flow_observation(self.gateway, read)
        documents["/execution?limit=200&offset=0"]["executions"].pop()
        documents["/execution?limit=200&offset=0"]["total"] = 1
        for key, value, message in (("plan_hash", "f" * 64, "plan"),
                                    ("decision_id", "different", "plan"),
                                    ("node_attempts", 3, "recovery"),
                                    ("node_id", "00000000-0000-4000-8000-000000000003", "recovery")):
            changed = {**self.gateway, key: value}
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, message):
                self.module.flow_observation(changed, read)
        for suffix in documents:
            removed = {key: value for key, value in documents.items() if key != suffix}
            def missing_read(url, *_args):
                for key, value in removed.items():
                    if url.endswith(key):
                        return value, "e" * 64
                raise ValueError("native gateway read unavailable")
            with self.subTest(missing=suffix), self.assertRaisesRegex(ValueError, "unavailable"):
                self.module.flow_observation(self.gateway, missing_read)

    def test_complete_execution_inventory_refuses_gaps_replays_and_changed_pages(self):
        rows = [{"id": f"execution-{index}", "node_id": f"00000000-0000-4000-8000-{index + 1000:012d}",
                 "cycle": 1, "action_overflow": False, "actions": []} for index in range(201)]
        rows[0]["node_id"] = self.node_id
        rows[0]["actions"] = [self.action("action-0")]
        rows[-1]["actions"] = [self.action("action-200", "unknown", None)]
        first = {"flow_id": self.flow_id, "legacy": False, "limit": 200, "total": 201,
                 "offset": 0, "executions": rows[:200]}
        last = {**first, "offset": 200, "executions": rows[200:]}
        documents = {0: first, 200: last}
        reads = []

        def read(url, authorization, allowed_hosts):
            self.assertEqual((authorization, allowed_hosts),
                             ("Bearer example-test-only", ["gateway.example.invalid"]))
            if "/execution?" in url:
                offset = int(url.split("offset=", 1)[1])
                reads.append(offset)
                return self.copy(documents[offset]), "e" * 64
            if url.endswith("/plans"):
                return [{"version": 3, "plan_hash": "c" * 64,
                         "accepted_by_decision_id": "approved-decision", "superseded_at": None,
                         "plan_document": {"flow_slug": "fixture-flow", "origin_ref": {"issue_number": 8887}}}], "e" * 64
            if "/recovery?" in url:
                return {"contract": "node-recovery-v1", "flow_id": self.flow_id, "node_id": self.node_id,
                        "attempts": 2, "revision": "d" * 64}, "e" * 64
            if "/human-decisions?" in url:
                return {"scope": "human-decision-ledger-v1", "flow_id": self.flow_id,
                        "started_at": self.gateway["window_started_at"],
                        "ended_at": self.gateway["window_ended_at"], "complete": True,
                        "decisions": []}, "e" * 64
            self.fail("unexpected native read")

        observed = self.module.flow_observation(self.gateway, read)
        self.assertEqual(reads, [0, 200, 0, 200])
        self.assertEqual((observed["observed_action_count"], observed["flow_unresolved_action_count"]), (1, 1))
        for change, message in (
                (lambda: last["executions"][0]["actions"][0].update(id="action-0"), "repeats an action"),
                (lambda: last["executions"][0]["actions"].append(
                    {**self.action("action-new"), "operation_key": "operation:action-200"}),
                 "repeats an action"),
                (lambda: last["executions"][0]["actions"][0].pop("operation_key"), "incomplete"),
                (lambda: last["executions"][0]["actions"][0].update(resolved=True), "inconsistent"),
                (lambda: last["executions"][0]["actions"][0].update(status="future"), "incomplete")):
            previous = self.copy(documents)
            change()
            with self.assertRaisesRegex(ValueError, message):
                self.module.flow_observation(self.gateway, read)
            documents.clear()
            documents.update(previous)
            first, last = documents[0], documents[200]
        for change, message in (
                (lambda: last.update(offset=201), "missing or truncated"),
                (lambda: last.update(total=202), "missing or truncated"),
                (lambda: last["executions"][0].update(id="execution-0"), "repeats an execution"),
                (lambda: first.update(total=1001), "missing or truncated")):
            previous = self.copy(documents)
            change()
            with self.assertRaisesRegex(ValueError, message):
                self.module.flow_observation(self.gateway, read)
            documents.clear()
            documents.update(previous)
            first, last = documents[0], documents[200]

        calls = 0
        def changing_read(url, *arguments):
            nonlocal calls
            document, digest = read(url, *arguments)
            if "/execution?" in url:
                calls += 1
                if calls == 4:
                    document["executions"][0]["actions"] = [self.action("action-200", receipt="changed")]
            return document, digest
        with self.assertRaisesRegex(ValueError, "changed during readback"):
            self.module.flow_observation(self.gateway, changing_read)

    def test_actions_readback_rejects_changed_run_attempt_or_missing_window(self):
        run = {"id": 123, "run_attempt": 2, "head_sha": "c" * 40, "event": "workflow_dispatch",
               "path": ".github/workflows/devlake-poc-qualify.yml@refs/heads/main", "conclusion": None}
        jobs = {"jobs": [{"id": index + 1000, "name": f"window-{index:02} / observe", "run_id": 123,
                          "conclusion": "success"} for index in range(12)], "total_count": 12}
        def read(path):
            self.assertIn("/runs/123", path)
            return (jobs if "/jobs?" in path else run), "f" * 64
        self.assertEqual(self.module.workflow_observation(self.pins, read)["window_count"], 12)
        for document, key, value in ((run, "run_attempt", 1), (run, "head_sha", "f" * 40),
                                     (jobs, "total_count", 11)):
            document[key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "run, attempt or job"):
                self.module.workflow_observation(self.pins, read)
            document[key] = 2 if key == "run_attempt" else "c" * 40 if key == "head_sha" else 12
        jobs["jobs"].pop()
        jobs["total_count"] = 11
        with self.assertRaisesRegex(ValueError, "observation windows"):
            self.module.workflow_observation(self.pins, read)

    def test_paged_workflow_jobs_require_complete_stable_unique_run_inventory(self):
        run = {"id": 123, "run_attempt": 2, "head_sha": "c" * 40, "event": "workflow_dispatch",
               "path": ".github/workflows/devlake-poc-qualify.yml@refs/heads/main", "conclusion": None}
        jobs = [{"id": index + 1000, "name": f"window-{index:02} / observe" if index < 12
                 else f"other-{index}", "run_id": 123, "conclusion": "success"}
                for index in range(101)]
        seen = []
        changed = False

        def read(path):
            seen.append(path)
            if "/jobs?" not in path:
                return run, "a" * 64
            first = "&page=2" not in path
            listing = jobs[:100] if first else jobs[100:]
            if changed and first and seen.count(path) == 2:
                listing = [*listing[:-1], {**listing[-1], "conclusion": "failure"}]
            return {"total_count": 101, "jobs": self.copy(listing)}, ("b" if first else "d") * 64

        measured = self.module.workflow_observation(self.pins, read)
        self.assertEqual(measured["window_count"], 12)
        self.assertEqual(len(seen), 5)
        self.assertEqual(measured["attempt_jobs_sha256"], hashlib.sha256(
            json.dumps(["b" * 64, "d" * 64], separators=(",", ":")).encode()).hexdigest())
        for mutate, message in (
                (lambda: jobs[-1].update(id=jobs[0]["id"]), "inventory differs"),
                (lambda: jobs[-1].update(run_id=999), "inventory differs"),
                (lambda: jobs.pop(), "inventory differs")):
            previous = self.copy(jobs)
            mutate()
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.module.workflow_observation(self.pins, read)
            jobs[:] = previous
        seen.clear()
        changed = True
        with self.assertRaisesRegex(ValueError, "changed during readback"):
            self.module.workflow_observation(self.pins, read)

    def test_missing_checkpoint_or_changed_pins_refuse_native_measurement(self):
        manifest = self.copy(self.pins)
        manifest["requirements"] = [{"issue_number": 8888, "body_sha256": "e" * 64}]
        manifest["acceptance_mapping_sha256"] = "f" * 64
        mapping_selection = {"source_revision": manifest["source_revision"],
                             "mapping_sha256": manifest["acceptance_mapping_sha256"]}
        manifest["launch"] = {"planned_start_at": self.gateway["window_started_at"],
                              "workflow_until": self.gateway["window_ended_at"]}
        config = {"requirements": manifest["requirements"],
                  "acceptance_mapping_sha256": manifest["acceptance_mapping_sha256"],
                  "source_revision": manifest["source_revision"],
                  "definition_revision": manifest["definition_revision"],
                  "dispatch_revision": "c" * 40, "gateway": self.gateway}
        def workflow(_pins):
            return {"window_count": 12}
        def checkpoint(*_args):
            return {"window_count": 12, "scope": "offline-checkpoint-correlated-with-native-readbacks",
                    "operation_id_sha256": VERIFY.hashlib.sha256(b"timed-soak-operation-1").hexdigest()}
        def flow(flow_config):
            self.assertEqual(flow_config["requirements"], manifest["requirements"])
            self.assertEqual(flow_config["acceptance_mapping"], mapping_selection)
            return {"observed_action_count": 1, "unresolved_action_count": 0,
                    "accepted_requirements_sha256": hashlib.sha256(json.dumps(
                        [(8888, "e" * 64)], separators=(",", ":")).encode()).hexdigest(),
                    "accepted_mapping_sha256": hashlib.sha256(json.dumps(
                        mapping_selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}
        operation = {"campaign_run_id": manifest["run_id"],
                     "campaign_run_attempt": manifest["run_attempt"],
                     "source_revision": manifest["source_revision"],
                     "definition_revision": manifest["definition_revision"], "pilot_node_id": self.node_id,
                     "successor_node_id": "00000000-0000-4000-8000-000000000004", "merge_sha": "b" * 40}
        config["fixture_operation"] = operation
        repair = lambda _: {"scope": "independent-native-fixture-repair-observation",
                            "campaign_run_id": manifest["run_id"],
                            "campaign_run_attempt": manifest["run_attempt"],
                            "source_revision": manifest["source_revision"],
                            "definition_revision": manifest["definition_revision"],
                            "invocation_sha256": VERIFY.hashlib.sha256(b"orch:00000000-0000-4000-8000-000000000005").hexdigest(),
                            "merge_sha": "b" * 40, "credential_epoch": 2,
                            "successor_node_sha256": VERIFY.hashlib.sha256(operation["successor_node_id"].encode()).hexdigest(),
                            **{field: "a" * 64 for field in ("gateway_sha256", "flow_id_sha256", "worker_report_sha256",
                                                              "worker_exit_sha256", "rotation_sha256", "failed_workflow_run_sha256")}}
        def requirements(_selection, _cutoff):
            return {"scope": "pinned-requirements-readback", "issue_count": 1, "snapshot_sha256": "a" * 64}
        def mapping(revision, digest, _bindings, approval, cutoff):
            self.assertEqual(approval, mapping_selection)
            self.assertEqual(cutoff, manifest["launch"]["planned_start_at"])
            return {"scope": "pinned-acceptance-mapping-readback", "source_revision": revision,
                    "mapping_sha256": digest, "criterion_count": 49, "pilot_criterion_count": 46,
                    "plan_binding_sha256": hashlib.sha256(json.dumps(
                        mapping_selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                    "selector_count": 39, "selectors_sha256": "a" * 64}
        result = self.module.collect(manifest, config, "/private", "/private/manifest.json",
                                     workflow, flow, checkpoint, lambda *_: {"scope": "independent-authority-readback"},
                                     repair, requirements, mapping)
        self.assertEqual(result["scope"], "live-source-measurement")
        self.assertEqual(result["observations"]["requirements"], requirements(None, None))
        self.assertEqual(result["observations"]["acceptance_mapping"],
                         mapping(manifest["source_revision"], manifest["acceptance_mapping_sha256"],
                                 None, mapping_selection, manifest["launch"]["planned_start_at"]))
        self.assertEqual(result["observations"]["recovery_scenario"]["outcome"], "pass")
        self.assertNotIn("authority_snapshot_valid", json.dumps(result))
        self.assertNotIn("resume_qualified", json.dumps(result))
        with self.assertRaisesRegex(ValueError, "plan requirement revisions"):
            self.module.collect(manifest, config, "/private", "/private/manifest.json", workflow,
                                lambda selection: {**flow(selection),
                                           "accepted_requirements_sha256": "f" * 64},
                                checkpoint, lambda *_: {}, repair, requirements, mapping)
        with self.assertRaisesRegex(ValueError, "timed operation"):
            self.module.collect(manifest, config, "/private", "/private/manifest.json", workflow, flow,
                                lambda *_: {**checkpoint(), "operation_id_sha256": repair(None)["invocation_sha256"]},
                                lambda *_: {}, repair, requirements, mapping)
        with self.assertRaisesRegex(ValueError, "revision pins"):
            self.module.collect(manifest, {**config, "definition_revision": "changed"}, "", "",
                                workflow, flow, checkpoint, lambda *_: {"scope": "independent-authority-readback"},
                                repair, requirements, mapping)
        with self.assertRaisesRegex(ValueError, "provider dispatch source revision"):
            self.module.collect(manifest, {**config, "gateway": {**self.gateway,
                               "provider_dispatch": {"source_revision": "b" * 40}}}, "", "",
                                workflow, flow, checkpoint, lambda *_: {"scope": "independent-authority-readback"},
                                repair, requirements, mapping)
        with self.assertRaisesRegex(ValueError, "checkpoint windows"):
            self.module.collect(manifest, config, "", "", workflow, flow,
                                lambda *_args: {"window_count": 11}, lambda *_: {}, repair, requirements, mapping)
        with self.assertRaisesRegex(ValueError, "checkpoint unavailable"):
            self.module.collect(manifest, config, "", "", workflow, flow,
                                lambda *_args: (_ for _ in ()).throw(ValueError("checkpoint unavailable")), lambda *_: {}, repair, requirements, mapping)

        with self.assertRaisesRegex(ValueError, "requirements selection"):
            self.module.collect(manifest, {**config, "requirements": []}, "", "", workflow, flow,
                                checkpoint, lambda *_: {}, repair, requirements, mapping)
        with self.assertRaisesRegex(ValueError, "acceptance mapping"):
            self.module.collect(manifest, {**config, "acceptance_mapping_sha256": "0" * 64}, "", "", workflow, flow,
                                checkpoint, lambda *_: {}, repair, requirements, mapping)
        with self.assertRaisesRegex(ValueError, "plan acceptance mapping"):
            self.module.collect(manifest, config, "", "", workflow,
                                lambda selection: {**flow(selection), "accepted_mapping_sha256": "0" * 64},
                                checkpoint, lambda *_: {}, repair, requirements, mapping)
        with self.assertRaisesRegex(ValueError, "human-decision window"):
            self.module.collect(manifest, {**config, "gateway": {**self.gateway, "window_ended_at": "2026-11-04T00:00:00+00:00"}},
                                "", "", workflow, flow, checkpoint, lambda *_: {}, repair, requirements, mapping)
        with self.assertRaisesRegex(ValueError, "requirements snapshot"):
            self.module.collect(manifest, config, "", "", workflow, flow, checkpoint, lambda *_: {},
                                repair, lambda *_: {"scope": "pinned-requirements-readback", "issue_count": 1}, mapping)
        with self.assertRaisesRegex(ValueError, "acceptance mapping snapshot"):
            self.module.collect(manifest, config, "", "", workflow, flow, checkpoint, lambda *_: {}, repair,
                                requirements, lambda *_: {**mapping(manifest["source_revision"], "f" * 64, None,
                                                                     mapping_selection,
                                                                     manifest["launch"]["planned_start_at"]),
                                                           "pilot_criterion_count": 40})
        with self.assertRaisesRegex(ValueError, "acceptance mapping snapshot"):
            self.module.collect(manifest, config, "", "", workflow, flow, checkpoint, lambda *_: {}, repair,
                                requirements, lambda *_: {**mapping(*_[:5]), "plan_binding_sha256": None})
        with self.assertRaisesRegex(ValueError, "acceptance mapping snapshot"):
            self.module.collect(manifest, config, "", "", workflow, flow, checkpoint, lambda *_: {}, repair,
                                requirements, lambda *_: {**mapping(*_[:5]), "selector_count": 38})

    def test_checkpoint_readback_is_explicitly_offline(self):
        from unittest.mock import patch
        root = "/private"
        manifest = "/private/campaign/manifest.json"
        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        frozen = {"updates": [{"update_id": f"private-{index}",
                               "provider": "github" if index % 2 else "jira", "revision": "r1",
                               "source_at": (start + timedelta(hours=48 * index / 19)).isoformat()}
                              for index in range(20)]}
        limits = {"approved": True, "limits": LIMITS}
        checkpoint = {"batches": {f"window-{index:02}": "a" * 64 for index in range(12)},
                      "continuation": {"operation": {"data": {"operation_id": "timed-soak-operation-1"}}},
                      "frozen_sha256": self.module.resume_campaign.campaign._digest(frozen),
                      "limits_sha256": self.module.resume_campaign.campaign._digest(limits),
                      "reads": [{"update_id": update["update_id"], "revision": "r1",
                                 "authorized": True,
                                 "read_at": (datetime.fromisoformat(update["source_at"]) +
                                             timedelta(minutes=14)).isoformat()}
                                for update in frozen["updates"]],
                      "query_seconds": [2], "jobs": [{"vcpu": 1, "memory_mib": 128}],
                      "storage_gib_per_cell": [1],
                      "cost_usd": {"estimate": 1, "billed": 1, "basis": "fixture"}}
        report = {"sample_sha256": checkpoint["frozen_sha256"], "batch_count": 12}
        def calculate_report():
            report["freshness"] = VERIFY.freshness(frozen["updates"], checkpoint["reads"], LIMITS)
            report["bounds"] = VERIFY.operating_bounds(checkpoint, limits)
        calculate_report()
        with patch.object(self.module.resume_campaign, "campaign_from_manifest", return_value="campaign"), \
                patch.object(self.module.resume_campaign, "qualify_unattended", return_value={
                    "scope": "offline-evidence-evaluation", "status": "pass", "scenario": "AC-02-c3"}), \
                patch.object(self.module.resume_campaign, "admitted",
                             return_value=(Path(manifest).parent, frozen, limits, start)), \
                patch.object(self.module.resume_campaign, "_read_private",
                             side_effect=lambda path, kind: checkpoint if kind == "checkpoint" else report):
            result = self.module.checkpoint_observation(root, manifest, "a" * 40)
            self.assertEqual((result["freshness"]["status"], result["freshness"]["matched"],
                              result["freshness"]["p95_minutes"], result["bounds"]["status"]),
                             ("pass", 20, 14, "pass"))
            self.assertNotIn("private-", json.dumps(result))
            self.assertEqual(result["continuation"], {"scope": "offline-evidence-evaluation",
                                                       "status": "pass", "scenario": "AC-02-c3"})
            for read in checkpoint["reads"]:
                read["read_at"] = (datetime.fromisoformat(read["read_at"]) +
                                   timedelta(minutes=2)).isoformat()
            with self.assertRaisesRegex(ValueError, "freshness or bounds differ"):
                self.module.checkpoint_observation(root, manifest, "a" * 40)
            calculate_report()
            failed = self.module.checkpoint_observation(root, manifest, "a" * 40)
            self.assertEqual((failed["freshness"]["status"], failed["freshness"]["p95_minutes"]),
                             ("fail", 16))
            checkpoint["cost_usd"]["billed"] = 101
            with self.assertRaisesRegex(ValueError, "freshness or bounds differ"):
                self.module.checkpoint_observation(root, manifest, "a" * 40)
            calculate_report()
            exceeded = self.module.checkpoint_observation(root, manifest, "a" * 40)
            self.assertEqual(exceeded["bounds"]["status"], "fail")
            self.assertNotIn("billed", json.dumps(exceeded))
            checkpoint["limits_sha256"] = "f" * 64
            with self.assertRaisesRegex(ValueError, "sample or limits differ"):
                self.module.checkpoint_observation(root, manifest, "a" * 40)
        self.assertEqual(result["window_count"], 12)
        self.assertTrue(result["scope"].startswith("offline-"))
        with patch.object(self.module.resume_campaign, "campaign_from_manifest", return_value="campaign"), \
                patch.object(self.module.resume_campaign, "qualify_unattended", return_value={
                    "scope": "offline-evidence-evaluation", "status": "pass", "scenario": "wrong"}), \
                patch.object(self.module.resume_campaign, "admitted") as admitted:
            with self.assertRaisesRegex(ValueError, "checkpoint continuation is incomplete"):
                self.module.checkpoint_observation(root, manifest, "a" * 40)
            admitted.assert_not_called()
        with patch.object(self.module.resume_campaign, "campaign_from_manifest", side_effect=ValueError("no launch")):
            with self.assertRaisesRegex(ValueError, "no launch"):
                self.module.checkpoint_observation(root, manifest, "a" * 40)

    def test_protected_native_job_outputs_measurements_not_pilot_predicates(self):
        workflow = SOURCE.parents[4] / ".github/workflows/devlake-poc-native-source.yml"
        text = workflow.read_text()
        self.assertIn("secrets.ADP_DEVLAKE_NATIVE_SOURCE_CONFIG", text)
        self.assertIn("environment: adp-devlake-campaign", text)
        self.assertIn("devlake-native-readback-${{ github.run_id }}-${{ github.run_attempt }}", text)
        self.assertIn("uses: ./.github/actions/upload-ci-evidence-s3", text)
        self.assertIn("if: inputs.criterion_id == ''", text)
        self.assertIn("if: inputs.criterion_id != ''", text)
        self.assertIn("devlake-criterion-${{ inputs.criterion_id }}-${{ github.run_id }}-${{ github.run_attempt }}", text)
        self.assertIn("if-no-files-found: error", text)

    def test_protected_criterion_dispatch_keeps_original_ids_and_pinned_inventory(self):
        from unittest.mock import patch
        import result_criterion_source

        plan = SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
        manifest = {"source_revision": "a" * 40,
                    "acceptance_mapping_sha256": hashlib.sha256(plan.read_bytes()).hexdigest()}
        config = {"observer_revision": "c" * 40, "lineage": {"kind": "lineage"},
                  "result_projection": {"kind": "results"}, "current_policy": {"kind": "policy"}}
        received = []

        def emit(manifest, row, selection):
            received.append((row["criterion_id"], selection["kind"]))
            return {"criterion_id": row["criterion_id"], "outcome": "not-run"}

        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(self.module, "private_json", side_effect=lambda path: manifest if path.name == "manifest.json" else config), \
                patch.object(result_criterion_source, "observe_projection", side_effect=emit), \
                patch.object(result_criterion_source, "observe_policy", side_effect=emit):
            for story in ("S06", "S13"):
                for number in range(1, 4):
                    criterion_id = f"{story}-AC-{number:02}"
                    output = Path(temporary) / (criterion_id + ".json")
                    self.assertEqual(self.module.main([
                        "--manifest", "/protected/manifest.json", "--config", "/protected/config.json",
                        "--root", temporary, "--revision", "c" * 40,
                        "--plan", str(plan), "--criterion-id", criterion_id,
                        "--output", str(output)]), 0)
                    self.assertEqual(json.loads(output.read_text()), {
                        "criterion_id": criterion_id, "outcome": "not-run"})
            output = Path(temporary) / "unavailable-lineage.json"
            self.assertEqual(self.module.main([
                "--manifest", "/protected/manifest.json", "--config", "/protected/config.json",
                "--root", temporary, "--revision", "c" * 40, "--plan", str(plan),
                "--criterion-id", "S05-AC-01", "--output", str(output)]), 1)
            self.assertFalse(output.exists())
        self.assertEqual(received, [(f"{story}-AC-{number:02}", kind)
                                    for story, kind in (("S06", "results"), ("S13", "policy"))
                                    for number in range(1, 4)])


class GenericDeliveryTests(unittest.TestCase):
    def setUp(self):
        SourceWorkflowReadbackTests.setUp(self)
        sys.path.insert(0, str(SOURCE.parent))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE.parent)))
        import delivery_receipt

        self.delivery = delivery_receipt
        self.target = {"account_id": "123456789012", "region": "us-east-1",
                       "resource_kind": "engineering-poc", "resource_id": "devlake-" + "a" * 40,
                       "component": "devlake-poc"}
        self.environment = {"adp_source_revision": "a" * 40, "adp_definition_revision": "b" * 40,
                            "GITHUB_SHA": "c" * 40, "ADP_DEVLAKE_WORKFLOW_SHA": "c" * 40,
                            "ADP_DEVLAKE_PROVIDER_SELECTION": json.dumps(self.selected["provider_selection"]),
                            "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2",
                            "GITHUB_REPOSITORY": "aws-e/adp", "GITHUB_REPOSITORY_ID": "12345",
                            "adp_contract_digest": "d" * 64, "adp_correlation": "sample-operation"}
        self.cleanup = {"scope": "live-source-measurement", "source_revision": "a" * 40,
                        "phase": "finalized", "observed_at": "2026-11-01T00:00:00Z",
                        "observations": {"cleanup": {
                            "scope": "registered-artifacts-only", "states": {"api": "absent"},
                            "pilot_id": self.target["resource_id"],
                            "account_id": self.target["account_id"], "region": self.target["region"]}}}
        self.cleanup_raw = json.dumps(self.cleanup, sort_keys=True).encode()
        self.manifest["delivery_cleanup_receipt"] = {
            "ref": "2043", "sha256": VERIFY.hashlib.sha256(self.cleanup_raw).hexdigest()}
        self.bindings["delivery_cleanup"] = {
            "workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
            "job": "observe", "artifact": "devlake-infrastructure-finalized-{run_id}-{run_attempt}",
            "dispatch_revision": "c" * 40}
        self.by_artifact["2043"] = self.cleanup_raw
        self.summary = VERIFY.pilot_document(
            self.manifest, self.plan, self.by_artifact.__getitem__)

    def receipt(self):
        return self.delivery.receipt(self.summary, self.manifest, self.plan, self.cleanup_raw,
                                     self.target, self.environment)

    def validate_source(self, raw=None):
        return self.delivery._delivery_observation(
            self.manifest, self.cleanup_raw if raw is None else raw,
            self.target, self.environment, self.pins, self.selected)

    def synthetic_qualified_input(self):
        """Exercise the delivery contract only; these are not produced pilot observations."""
        from provider_evidence import selection_digest

        summary = {**self.summary, "scope": "live-evidence-evaluation", "status": "pass",
                   "independent_verification": "confirmed", "gateway_revision": self.pins["source_revision"],
                   "dispatch_revision": self.selected["dispatch_revision"],
                   "provider_evidence_verified": True,
                   "provider_revisions_digest": selection_digest(self.selected["provider_selection"], self.pins["source_revision"]),
                   "criteria": {criterion_id: {"outcome": "pass"} for criterion_id in self.summary["criteria"]},
                   "required_passed": len(self.summary["criteria"]), "required_failed": 0,
                   "required_skipped": 0, "required_not_run": 0, "human_interventions": 0,
                   "unresolved_operations": [], "authority_snapshot_valid": True,
                   "requirements_snapshot_matches": True, "live_profile_contract_verified": True,
                   "recovery_scenario": {"scenario_id": "SCN-02", "outcome": "pass"},
                   "unattended": {"resume_qualified": True, "repair_qualified": True}}
        self.assertTrue(VERIFY.native_pilot_artifact(summary, self.selected, self.artifact_name, self.plan))
        return summary

    def github(self, path):
        if path == "repos/aws-e/adp/actions/artifacts/2043":
            return json.dumps({"name": "devlake-infrastructure-finalized-201-1", "expired": False,
                               "workflow_run": {"id": 201, "head_sha": "c" * 40}}).encode()
        if path == "repos/aws-e/adp/actions/runs/201":
            return json.dumps({"id": 201, "head_sha": "c" * 40, "conclusion": "success",
                               "event": "workflow_dispatch", "run_attempt": 1,
                               "path": ".github/workflows/devlake-poc-infrastructure-source.yml@refs/heads/main"}).encode()
        if path == "repos/aws-e/adp/actions/runs/201/attempts/1/jobs?per_page=100":
            return json.dumps({"total_count": 1, "jobs": [
                {"name": "observe", "conclusion": "success", "run_id": 201,
                 "runner_name": "protected-test-runner"}]}).encode()
        return SourceWorkflowReadbackTests.github(self, path)

    def test_independent_finalizer_source_cannot_bypass_incomplete_pilot(self):
        proposal = json.loads((SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/proposal.authored.json").read_text())
        def find_contract(value):
            if isinstance(value, dict):
                if value.get("evidence_artifact") == "devlake-pilot-delivery":
                    return value
                for item in value.values():
                    result = find_contract(item)
                    if result is not None:
                        return result
            elif isinstance(value, list):
                for item in value:
                    result = find_contract(item)
                    if result is not None:
                        return result
            return None
        contract = find_contract(proposal)
        self.assertIsNotNone(contract)
        self.assertTrue(contract["cleanup_required"])
        self.assertEqual(list(self.delivery.CHECKS), contract["required_checks"])
        workflow = (SOURCE.parents[4] / ".github/workflows/devlake-poc-qualify.yml").read_text()
        for name in ("adp_correlation", "adp_source_revision", "adp_definition_revision", "adp_contract_digest"):
            self.assertIn(name + ": ${{ inputs." + name + " }}", workflow)
        self.assertIn("name: devlake-pilot-delivery-${{ github.run_attempt }}", workflow)
        self.assertIn("uses: actions/upload-artifact@v4\n        with:\n          name: devlake-pilot-delivery-${{ github.run_attempt }}", workflow)
        self.assertIn("path: ${{ runner.temp }}/delivery.json", workflow)
        self.assertIn("--summary \"$RUNNER_TEMP/summary.json\"", workflow)
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        self.assertEqual(reader("2043"), self.cleanup_raw)
        self.assertEqual(self.validate_source()[0]["ref"], "2043")
        with self.assertRaisesRegex(ValueError, "pilot artifact"):
            self.receipt()

    def test_synthetic_qualified_input_emits_pinned_generic_receipt(self):
        summary = self.synthetic_qualified_input()
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        result = self.delivery.receipt(summary, self.manifest, self.plan, reader("2043"),
                                       self.target, self.environment)
        self.assertEqual(result["cleanup"], "passed")
        self.assertEqual([item["id"] for item in result["checks"]], list(self.delivery.CHECKS))
        self.assertEqual({item["outcome"] for item in result["checks"]}, {"passed"})
        self.assertEqual(result["checks"][-1]["evidence_ref"], "github/actions/artifacts/2043")
        self.assertEqual(result["checks"][0]["evidence_ref"],
                         "github/actions/runs/123/attempts/2/devlake-pilot")
        self.assertEqual((result["run_id"], result["run_attempt"], result["actual_revision"]),
                         (123, 2, "a" * 40))
        self.assertEqual((result["account_id"], result["region"], result["resource_id"]),
                         (self.target["account_id"], self.target["region"], self.target["resource_id"]))
        self.assertEqual((result["workflow_revision"], result["source_revision"]), ("c" * 40, "a" * 40))
        self.assertEqual(result["schema_version"], 2)

    def test_missing_or_failed_check_and_cleanup_never_publish(self):
        self.manifest.pop("delivery_cleanup_receipt")
        with self.assertRaisesRegex(ValueError, "cleanup receipt"):
            self.validate_source()
        self.manifest["delivery_cleanup_receipt"] = {
            "ref": "2043", "sha256": VERIFY.hashlib.sha256(self.cleanup_raw).hexdigest()}
        qualified = self.synthetic_qualified_input()
        qualified["criteria"].pop(next(iter(qualified["criteria"])))
        with self.assertRaisesRegex(ValueError, "pilot artifact"):
            self.delivery.receipt(qualified, self.manifest, self.plan, self.cleanup_raw,
                                  self.target, self.environment)
        qualified = self.synthetic_qualified_input()
        for changed in ("source_revision", "phase"):
            with self.subTest(changed=changed):
                original = self.cleanup[changed]
                self.cleanup[changed] = "wrong"
                raw = json.dumps(self.cleanup).encode()
                self.manifest["delivery_cleanup_receipt"]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
                with self.assertRaisesRegex(ValueError, "cleanup|identity"):
                    self.delivery.receipt(qualified, self.manifest, self.plan, raw,
                                          self.target, self.environment)
                self.cleanup[changed] = original
        self.cleanup["observations"]["cleanup"]["states"] = {}
        raw = json.dumps(self.cleanup).encode()
        self.manifest["delivery_cleanup_receipt"]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
        with self.assertRaisesRegex(ValueError, "cleanup"):
            self.delivery.receipt(qualified, self.manifest, self.plan, raw,
                                  self.target, self.environment)

    def test_wrong_source_binding_transport_and_target_refuse(self):
        binding = self.bindings["delivery_cleanup"].copy()
        self.bindings["delivery_cleanup"]["artifact"] = "unrelated-{run_id}-{run_attempt}"
        with self.assertRaisesRegex(ValueError, "finalized infrastructure source"):
            self.reader_module.approved_reader(self.manifest, self.plan, self.bindings, self.github)
        self.bindings["delivery_cleanup"] = binding
        qualified = self.synthetic_qualified_input()
        for field, value in (("adp_contract_digest", "wrong"), ("GITHUB_RUN_ATTEMPT", "3"),
                             ("adp_definition_revision", "c" * 40)):
            with self.subTest(field=field):
                original = self.environment[field]
                self.environment[field] = value
                with self.assertRaisesRegex(ValueError, "transport|pilot pins"):
                    self.delivery.receipt(qualified, self.manifest, self.plan, self.cleanup_raw,
                                          self.target, self.environment)
                self.environment[field] = original
        self.target["resource_id"] = "wrong-target"
        with self.assertRaisesRegex(ValueError, "identity"):
            self.delivery.receipt(qualified, self.manifest, self.plan, self.cleanup_raw,
                                  self.target, self.environment)

    def test_cli_missing_finalized_source_does_not_write_receipt(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "manifest.json"
            plan_path = Path(directory) / "plan.json"
            summary_path = Path(directory) / "summary.json"
            output = Path(directory) / "delivery.json"
            for path, content in ((manifest_path, self.manifest), (plan_path, self.plan),
                                  (summary_path, self.summary)):
                path.write_text(json.dumps(content))
            manifest_path.chmod(0o600)
            with patch.dict("os.environ", {**self.environment, "ADP_DEVLAKE_DELIVERY_TARGET": json.dumps(self.target),
                                            "ADP_DEVLAKE_SOURCE_BINDINGS": "{}"}):
                self.assertEqual(self.delivery.main(["--manifest", str(manifest_path), "--plan", str(plan_path),
                                                     "--summary", str(summary_path), "--output", str(output)]), 1)
            self.assertFalse(output.exists())

    def test_cli_refuses_unqualified_pilot_before_writing_delivery(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "manifest.json"
            plan_path = Path(directory) / "plan.json"
            summary_path = Path(directory) / "summary.json"
            output = Path(directory) / "delivery.json"
            for path, content in ((manifest_path, self.manifest), (plan_path, self.plan),
                                  (summary_path, self.summary)):
                path.write_text(json.dumps(content))
            manifest_path.chmod(0o600)
            with patch.dict("os.environ", {**self.environment, "ADP_DEVLAKE_DELIVERY_TARGET": json.dumps(self.target),
                                            "ADP_DEVLAKE_SOURCE_BINDINGS": json.dumps(self.bindings)}), \
                    patch.object(self.delivery, "approved_reader", return_value=lambda ref: self.cleanup_raw):
                self.assertEqual(self.delivery.main(["--manifest", str(manifest_path), "--plan", str(plan_path),
                                                     "--summary", str(summary_path), "--output", str(output)]), 1)
            self.assertFalse(output.exists())

    def test_synthetic_qualified_cli_writes_private_generic_receipt(self):
        import stat
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "manifest.json"
            plan_path = Path(directory) / "plan.json"
            summary_path = Path(directory) / "summary.json"
            output = Path(directory) / "delivery.json"
            for path, content in ((manifest_path, self.manifest), (plan_path, self.plan),
                                  (summary_path, self.synthetic_qualified_input())):
                path.write_text(json.dumps(content))
            manifest_path.chmod(0o600)
            with patch.dict("os.environ", {**self.environment, "ADP_DEVLAKE_DELIVERY_TARGET": json.dumps(self.target),
                                            "ADP_DEVLAKE_SOURCE_BINDINGS": json.dumps(self.bindings)}), \
                    patch.object(self.delivery, "approved_reader",
                                 side_effect=lambda manifest, plan, bindings:
                                 self.reader_module.approved_reader(manifest, plan, bindings, self.github)):
                self.assertEqual(self.delivery.main(["--manifest", str(manifest_path), "--plan", str(plan_path),
                                                     "--summary", str(summary_path), "--output", str(output)]), 0)
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            result = json.loads(output.read_text())
            self.assertEqual(set(result), {"schema_version", "contract_digest", "correlation", "repository_id",
                                           "run_id", "run_attempt", "workflow_path", "workflow_revision",
                                           "source_revision", "actual_revision", "account_id", "region",
                                           "resource_kind", "resource_id", "component", "checks", "cleanup",
                                           "produced_at"})
            self.assertEqual(result["schema_version"], 2)
            self.assertEqual(result["workflow_path"], ".github/workflows/devlake-poc-qualify.yml")
            self.assertEqual([item["id"] for item in result["checks"]], list(self.delivery.CHECKS))
            self.assertEqual(result["resource_id"], self.target["resource_id"])

    def test_delivery_refuses_forged_or_stale_provider_summary(self):
        self.summary = self.synthetic_qualified_input()
        self.summary["provider_revisions_digest"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "provider evidence"):
            self.receipt()
        self.summary["provider_revisions_digest"] = VERIFY.hashlib.sha256(
            json.dumps(self.selected["provider_selection"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        self.environment.pop("ADP_DEVLAKE_PROVIDER_SELECTION")
        with self.assertRaises(ValueError):
            self.receipt()



class AuthorityProviderReadbackTests(unittest.TestCase):
    def setUp(self):
        CampaignAuthorityTests.setUp(self)
        import copy
        import io
        import authority_readback
        import zipfile
        self.copy = copy.deepcopy
        self.io = io
        self.zipfile = zipfile
        self.observer = authority_readback
        self.config.update(correlation=self.context["ADP_CORRELATION"],
                           contract_digest=self.context["ADP_CONTRACT_DIGEST"],
                           source_revision="a" * 40, definition_revision="b" * 40)
        self.pins = {"source_revision": "a" * 40, "definition_revision": "b" * 40,
                     "dispatch_revision": "c" * 40, "run_id": "123", "run_attempt": "1"}
        body = {"correlation": self.config["correlation"], "source_revision": "a" * 40,
                "dispatch_revision": "c" * 40, "workflow": self.module.WORKFLOW,
                "role_arn": self.config["role_arn"], "mutation_role_arn": self.config["mutation_role_arn"],
                "contract_digest": self.config["contract_digest"]}
        reply = {"authorized": True, "target": self.target, "source_revision": "a" * 40,
                 "contract_digest": self.config["contract_digest"], "run_id": "123", "run_attempt": "1"}
        self.receipt = self.module.public_receipt({"scope": "bound-campaign-target-authorization",
                                                   "request": body, "response": reply,
                                                   "run_id": "123", "run_attempt": "1"})
        self.run = {"id": 123, "run_attempt": 1, "head_sha": "c" * 40,
                    "event": "workflow_dispatch", "conclusion": None,
                    "path": ".github/workflows/devlake-poc-qualify.yml@refs/heads/main",
                    "display_title": "ADP deployment " + self.config["correlation"]}
        self.jobs = {"total_count": 1, "jobs": [{"name": "authority", "run_id": 123,
                                                 "conclusion": "success", "runner_name": "protected-runner"}]}
        self.artifacts = {"total_count": 1, "artifacts": [
            {"id": 99, "name": "devlake-authority-123-1", "expired": False,
             "workflow_run": {"id": 123, "head_sha": "c" * 40}}]}

    def read(self, path):
        if path.endswith("/zip"):
            data = self.io.BytesIO()
            with self.zipfile.ZipFile(data, "w") as archive:
                archive.writestr("observation.json", json.dumps(self.receipt))
            return data.getvalue()
        if path.endswith("/artifacts?per_page=100"):
            return json.dumps(self.artifacts).encode()
        if path.endswith("/jobs?per_page=100"):
            return json.dumps(self.jobs).encode()
        if path.endswith("/runs/123"):
            return json.dumps(self.run).encode()
        self.fail("unapproved provider readback")

    def test_completed_bound_job_and_exact_artifact_are_independently_observed(self):
        observed = self.observer.observe(self.pins, self.config, self.read)
        self.assertEqual(observed["scope"], "independent-authority-readback")
        self.assertEqual(observed["artifact_id"], "99")
        self.assertEqual(len(observed["receipt_sha256"]), 64)
        self.assertNotIn("fixture-one", json.dumps(observed))
        self.assertNotIn(self.config["correlation"], json.dumps(observed))

    def test_admitted_second_attempt_reauthorizes_exact_provider_job(self):
        self.pins["run_attempt"] = "2"
        self.run["run_attempt"] = 2
        self.artifacts["artifacts"][0]["name"] = "devlake-authority-123-2"
        self.receipt["run_attempt"] = "2"
        reply = {"authorized": True, "target": self.target, "source_revision": "a" * 40,
                 "contract_digest": self.config["contract_digest"], "run_id": "123", "run_attempt": "2"}
        self.receipt["response_sha256"] = VERIFY.hashlib.sha256(
            json.dumps(reply, sort_keys=True).encode()).hexdigest()
        observed = self.observer.observe(self.pins, self.config, self.read)
        self.assertEqual(observed["artifact_id"], "99")
        with self.assertRaisesRegex(ValueError, "provenance differs"):
            self.observer.observe({**self.pins, "run_attempt": "3"}, self.config, self.read)

    def test_scn01_bound_oidc_job_and_independent_artifact_scenario(self):
        context = {**self.context, "GITHUB_SHA": "c" * 40, "GITHUB_WORKFLOW_SHA": "c" * 40,
                   "ADP_SOURCE_REVISION": "a" * 40, "ADP_DEFINITION_REVISION": "b" * 40}
        def request(_url, _headers, body=None):
            if body is None:
                return {"value": "fresh-oidc-token"}
            payload = json.loads(body)
            self.assertEqual((payload["source_revision"], payload["dispatch_revision"]),
                             ("a" * 40, "c" * 40))
            return {"authorized": True, "target": self.target,
                    "source_revision": payload["source_revision"],
                    "contract_digest": payload["contract_digest"], "run_id": "123", "run_attempt": "1"}
        self.receipt = self.module.public_receipt(self.module.authorize(self.config, context, request))
        observed = self.observer.observe(self.pins, self.config, self.read)
        self.assertEqual(observed["dispatch_revision"], "c" * 40)
        self.receipt["contract_digest"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "protected pins differ"):
            self.observer.observe(self.pins, self.config, self.read)

    def test_foreign_replayed_missing_and_revoked_links_refuse(self):
        changes = ((self.run, "run_attempt", 2), (self.run, "head_sha", "b" * 40),
                   (self.run, "conclusion", "failure"), (self.run, "display_title", "ADP deployment other"),
                   (self.jobs["jobs"][0], "conclusion", "failure"),
                   (self.jobs["jobs"][0], "runner_name", None),
                   (self.artifacts["artifacts"][0], "expired", True),
                   (self.artifacts["artifacts"][0], "name", "devlake-authority-999-1"),
                   (self.artifacts["artifacts"][0]["workflow_run"], "head_sha", "b" * 40),
                   (self.receipt, "request_sha256", "f" * 64),
                   (self.receipt, "target_sha256", "f" * 64))
        for target, field, changed in changes:
            original = target[field]
            target[field] = changed
            with self.subTest(field=field, changed=changed), self.assertRaises(ValueError):
                self.observer.observe(self.pins, self.config, self.read)
            target[field] = original
        for field, changed in (("run_attempt", "0"), ("definition_revision", "f" * 40)):
            with self.subTest(pin=field), self.assertRaisesRegex(ValueError, "pins differ"):
                self.observer.observe({**self.pins, field: changed}, self.config, self.read)
        with self.assertRaisesRegex(ValueError, "configuration"):
            self.observer.observe(self.pins, {}, self.read)


class FixtureInterruptionTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE.parent))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE.parent)))
        import fixture_recovery

        self.fixture = fixture_recovery
        self.config = {"fixture_id": "owned-example", "consent_ref": "private-consent-ref",
                       "repository_id": "42", "campaign_run_id": "123",
                       "source_revision": "a" * 40, "definition_revision": "b" * 40,
                       "fixtures": {
                           "worker": {"run_id": "201", "run_attempt": 1, "dispatch_revision": "c" * 40,
                                      "workflow": ".github/workflows/fixture-worker.yml", "job": "worker"},
                           "workflow": {"run_id": "202", "run_attempt": 1, "dispatch_revision": "d" * 40,
                                        "workflow": ".github/workflows/fixture-continuation.yml", "job": "continue"}}}
        self.manifest = {"run_id": "123", "source_revision": "a" * 40, "definition_revision": "b" * 40}
        self.states = {"201": "running", "202": "running"}
        self.calls = []

    def api(self, method, path):
        self.calls.append((method, path))
        run_id = path.split("/runs/", 1)[1].split("/", 1)[0]
        state = self.states[run_id]
        fixture = next(item for item in self.config["fixtures"].values() if item["run_id"] == run_id)
        if method == "POST":
            if path.endswith("/cancel") and state == "running":
                self.states[run_id] = "cancelled"
            elif path.endswith("/rerun") and state == "cancelled":
                self.states[run_id] = "restored"
            else:
                raise AssertionError("unadmitted fixture effect")
            return b""
        attempt = 2 if state == "restored" else 1
        if "/jobs?" in path:
            result = {"total_count": 1, "jobs": [{"id": int(run_id) + 1000, "name": fixture["job"],
                      "run_id": int(run_id), "runner_name": "protected-test-runner",
                      "status": "in_progress" if state == "running" else "completed",
                      "conclusion": None if state == "running" else "cancelled" if state == "cancelled" else "success"}]}
        else:
            result = {"id": int(run_id), "run_attempt": attempt, "head_sha": fixture["dispatch_revision"],
                      "event": "workflow_dispatch", "display_title": fixture.get("display_title", "DevLake fixture owned-example"),
                      "repository": {"id": 42}, "path": fixture["workflow"] + "@refs/heads/main",
                      "status": "in_progress" if state == "running" else "completed",
                      "conclusion": None if state == "running" else "cancelled" if state == "cancelled" else "success"}
        return json.dumps(result).encode()

    def test_native_release_title_is_pinned_before_interruption(self):
        workflow = self.config["fixtures"]["workflow"]
        workflow["display_title"] = "ADP deployment orch:00000000-0000-4000-8000-000000000005"
        result = self.fixture.exercise(self.config, self.manifest, self.api, lambda _: None)
        self.assertEqual(result["runs"]["workflow"]["run_attempt"], 2)
        self.calls.clear()
        self.states = {"201": "running", "202": "running"}
        workflow["display_title"] = "unapproved fixture"
        with self.assertRaises(ValueError):
            self.fixture.exercise(self.config, self.manifest, self.api, lambda _: None)
        self.assertFalse(self.calls)

    def test_real_provider_contract_cancels_and_restarts_only_two_owned_fixture_runs(self):
        result = self.fixture.exercise(self.config, self.manifest, self.api, lambda _: None)
        self.assertEqual(result["scope"], "owned-fixture-interruption-and-restart")
        self.assertEqual({name: entry["run_attempt"] for name, entry in result["runs"].items()},
                         {"worker": 2, "workflow": 2})
        self.assertNotIn("private-consent-ref", json.dumps(result))
        effects = [path for method, path in self.calls if method == "POST"]
        self.assertEqual(effects, [f"repos/aws-e/adp/actions/runs/{run_id}/{action}"
                                   for action in ("cancel", "rerun") for run_id in ("201", "202")])
        self.assertTrue(any("/attempts/2/jobs?" in path for method, path in self.calls if method == "GET"))
        workflow = (SOURCE.parents[4] / ".github/workflows/devlake-poc-qualify.yml").read_text()
        self.assertIn("needs: [fixture-recovery]", workflow)
        self.assertIn("secrets.ADP_DEVLAKE_FIXTURE_CONFIG", workflow)
        self.assertIn("actions: write", workflow)

    def test_missing_consent_foreign_runner_or_pilot_run_refuses_before_effects(self):
        import copy

        for mutate in (lambda config: config.pop("consent_ref"),
                       lambda config: config["fixtures"]["worker"].update(run_id="123"),
                       lambda config: config["fixtures"]["worker"].update(workflow=".github/workflows/devlake-poc-qualify.yml"),
                       lambda config: config["fixtures"]["worker"].update(dispatch_revision="f" * 40),
                       lambda config: config["fixtures"]["workflow"].update(run_id="201")):
            altered = copy.deepcopy(self.config)
            mutate(altered)
            self.calls.clear()
            with self.subTest(altered=altered), self.assertRaises(ValueError):
                self.fixture.exercise(altered, self.manifest, self.api, lambda _: None)
            self.assertFalse(any(method == "POST" for method, _ in self.calls))
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "campaign pins"):
            self.fixture.exercise(self.config, {**self.manifest, "source_revision": "f" * 40}, self.api)
        self.assertFalse(self.calls)

    def test_entry_point_persists_private_readback_only_after_verified_reruns(self):
        import io
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "fixture.json"
            manifest_path = Path(directory) / "manifest.json"
            output_path = Path(directory) / "interruption.json"
            journal_path = Path(directory) / "journal.json"
            config_path.write_text(json.dumps(self.config))
            manifest_path.write_text(json.dumps(self.manifest))
            config_path.chmod(0o600)
            manifest_path.chmod(0o600)
            actual = self.fixture.exercise
            with patch.object(self.fixture, "exercise", side_effect=lambda config, manifest, journal_path:
                              actual(config, manifest, self.api, lambda _: None, journal_path=journal_path)):
                self.assertEqual(self.fixture.main(["--config", str(config_path),
                                                     "--manifest", str(manifest_path),
                                                     "--output", str(output_path), "--journal", str(journal_path)]), 0)
            self.assertEqual(output_path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(output_path.read_text())["runs"]["worker"]["run_attempt"], 2)
            output_path.unlink()
            self.config.pop("consent_ref")
            config_path.write_text(json.dumps(self.config))
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                self.assertEqual(self.fixture.main(["--config", str(config_path),
                                                     "--manifest", str(manifest_path),
                                                     "--output", str(output_path), "--journal", str(journal_path)]), 1)
            self.assertNotIn("private-consent-ref", stderr.getvalue())
            self.assertFalse(output_path.exists())

    def test_journal_reattaches_after_lost_cancel_and_rerun_acknowledgements(self):
        with tempfile.TemporaryDirectory() as directory:
            journal_path = Path(directory) / "journal.json"
            lost = {"cancel": False, "rerun": False}

            def provider(method, path):
                result = self.api(method, path)
                if method == "POST" and path.endswith("/cancel") and not lost["cancel"]:
                    lost["cancel"] = True
                    raise RuntimeError("lost process after cancel")
                if method == "POST" and path.endswith("/rerun") and not lost["rerun"]:
                    lost["rerun"] = True
                    raise RuntimeError("lost process after rerun")
                return result

            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "lost process"):
                    self.fixture.exercise(self.config, self.manifest, provider, lambda _: None,
                                          journal_path=journal_path)
                self.assertEqual(journal_path.stat().st_mode & 0o777, 0o600)
            result = self.fixture.exercise(self.config, self.manifest, provider, lambda _: None,
                                           journal_path=journal_path)
            self.assertEqual(result["runs"]["worker"]["run_attempt"], 2)
            self.assertEqual([path for method, path in self.calls if method == "POST"],
                             [f"repos/aws-e/adp/actions/runs/{run_id}/{action}"
                              for action in ("cancel", "rerun") for run_id in ("201", "202")])
            self.assertEqual(self.fixture.exercise(self.config, self.manifest, provider, lambda _: None,
                                                   journal_path=journal_path), result)
            self.assertEqual(len([method for method, _ in self.calls if method == "POST"]), 4)
            self.config["fixture_id"] = "foreign"
            with self.assertRaisesRegex(ValueError, "journal does not match"):
                self.fixture.exercise(self.config, self.manifest, provider, lambda _: None,
                                      journal_path=journal_path)
            self.assertEqual(len([method for method, _ in self.calls if method == "POST"]), 4)

    def test_journal_does_not_repeat_unacknowledged_mutation(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            journal_path = Path(directory) / "journal.json"
            def lost_cancel(method, path):
                if method == "POST" and path.endswith("/cancel"):
                    raise ValueError("provider timed out")
                return self.api(method, path)
            with patch.object(self.fixture, "POLL_ATTEMPTS", 2):
                for _ in range(2):
                    with self.assertRaisesRegex(ValueError, "not independently observed"):
                        self.fixture.exercise(self.config, self.manifest, lost_cancel, lambda _: None,
                                              journal_path=journal_path)
            self.assertEqual(self.states, {"201": "running", "202": "running"})
            self.assertEqual(json.loads(journal_path.read_text())["cancel"], ["worker", "workflow"])
            self.assertFalse(any(method == "POST" for method, _ in self.calls))

    def test_queued_then_allocated_rerun_waits_for_exact_successful_attempt(self):
        queued_polls = {"201": 0, "202": 0}
        def provider(method, path):
            run_id = path.split("/runs/", 1)[1].split("/", 1)[0]
            if method == "POST":
                result = self.api(method, path)
                if path.endswith("/rerun"):
                    self.states[run_id] = "queued"
                return result
            state = self.states[run_id]
            result = json.loads(self.api(method, path))
            if state in ("queued", "allocating"):
                if "/jobs?" in path:
                    queued_polls[run_id] += 1
                    if state == "queued":
                        result = {"total_count": 0, "jobs": []}
                        self.states[run_id] = "allocating"
                    else:
                        result["jobs"][0].update(status="queued", conclusion=None, runner_name=None)
                        self.states[run_id] = "restored"
                else:
                    result.update(run_attempt=2, status="queued", conclusion=None)
            return json.dumps(result).encode()
        result = self.fixture.exercise(self.config, self.manifest, provider, lambda _: None)
        self.assertEqual(queued_polls, {"201": 2, "202": 2})
        self.assertEqual({name: run["run_attempt"] for name, run in result["runs"].items()},
                         {"worker": 2, "workflow": 2})
        self.assertNotIn("/runs/123/", json.dumps(self.calls))

    def test_queued_timeout_or_future_attempt_cannot_be_marked_restored(self):
        from unittest.mock import patch
        def stalled(method, path):
            run_id = path.split("/runs/", 1)[1].split("/", 1)[0]
            if method == "POST":
                result = self.api(method, path)
                if path.endswith("/rerun"):
                    self.states[run_id] = "queued"
                return result
            result = json.loads(self.api(method, path))
            if self.states[run_id] == "queued":
                if "/jobs?" in path:
                    result = {"total_count": 0, "jobs": []}
                else:
                    result.update(run_attempt=2, status="queued", conclusion=None)
            return json.dumps(result).encode()
        with patch.object(self.fixture, "POLL_ATTEMPTS", 2), self.assertRaisesRegex(ValueError, "not independently observed"):
            self.fixture.exercise(self.config, self.manifest, stalled, lambda _: None)
        self.assertEqual(self.states["201"], "queued")
        self.states = {"201": "running", "202": "running"}
        def future(method, path):
            result = json.loads(self.api(method, path)) if method == "GET" else None
            if result is not None and "/jobs?" not in path and self.states["201"] == "restored":
                result["run_attempt"] = 3
            return json.dumps(result).encode() if result is not None else self.api(method, path)
        with self.assertRaisesRegex(ValueError, "provenance differs"):
            self.fixture.exercise(self.config, self.manifest, future, lambda _: None)

    def test_unobserved_cancellation_or_restart_cannot_claim_recovery(self):
        def no_cancel(method, path):
            if method == "POST" and path.endswith("/cancel"):
                return b""
            return self.api(method, path)
        with self.assertRaisesRegex(ValueError, "not independently observed"):
            self.fixture.exercise(self.config, self.manifest, no_cancel, lambda _: None)
        self.assertNotIn("restored", self.states.values())


class NativeRepairReadbackTests(unittest.TestCase):
    def setUp(self):
        import json
        import sys
        sys.path.insert(0, str(SOURCE.parent))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE.parent)))
        import native_recovery

        self.module = native_recovery
        self.json = json
        self.config = {
            "url": "https://gateway.example.invalid", "allowed_hosts": ["gateway.example.invalid"],
            "authorization": "Bearer private-test-value", "flow_id": "00000000-0000-4000-8000-000000000001",
            "node_id": "00000000-0000-4000-8000-000000000002",
            "pilot_node_id": "00000000-0000-4000-8000-000000000003",
            "successor_node_id": "00000000-0000-4000-8000-000000000004",
            "cycle": 2, "repair_cycle": 1, "invocation_id": "orch:00000000-0000-4000-8000-000000000005",
            "worker_operation_id": "00000000-0000-4000-8000-000000000006",
            "campaign_run_id": "123", "campaign_run_attempt": "2",
            "head": "a" * 40, "merge_sha": "b" * 40, "pull_number": 17,
            "repair_base_revision": "9" * 40, "source_revision": "a" * 40, "definition_revision": "d" * 40,
            "repository_id": "42", "ci_run_id": "501", "ci_attempt": 1,
            "failed_run_id": "500", "failed_attempt": 1, "failed_dispatch_revision": "a" * 40,
            "release_run_id": "502", "release_attempt": 1, "release_job": "deploy",
            "release_workflow": "fixture-release.yml",
            "release_dispatch_revision": "c" * 40, "required_checks": ["required / build"],
        }
        def action(kind, minute, fields, receipt_ref="private-receipt", status="succeeded"):
            return {"kind": kind, "status": status, "observed_at": None,
                    "created_at": f"2026-10-31T00:{minute:02}Z", "fields": fields, "receipt_ref": receipt_ref}
        self.gateway = {"contract": "operations-fixture-evidence-v1", "flow_id": self.config["flow_id"],
                        "node_id": self.config["node_id"], "cycle": 2, "node_state": "passed",
                        "execution_status": "concluded",
                        "continuation": {"claim_generation_advanced": True,
                                         "worker_report_sha256": "a" * 64,
                                         "failure_decision_sha256": "b" * 64,
                                         "continuation_decision_sha256": "c" * 64},
                        "credential_renewal": {"worker_report_sha256": "a" * 64,
                                               "credential_epoch": 2, "rotation_sha256": "d" * 64},
                        "worker_exit": {"worker_report_sha256": "a" * 64, "exit_sha256": "e" * 64,
                                        "source_revision": "a" * 40, "definition_revision": "d" * 40,
                                        "retired_at": "2026-10-31T00:10:00+00:00",
                                        "operation_sha256": native_recovery.hashlib.sha256(
                                            self.config["worker_operation_id"].encode()).hexdigest()}, "successor": {
                            "node_id": self.config["successor_node_id"], "observed_after_result": True},
                        "actions": [action("operations_task", minute, {"stage": stage, "state": "done", "repair_cycle": 1})
                                    for minute, stage in enumerate(("diagnose", "repair", "test", "publish", "deploy", "verify"), 1)] + [
                            action("operations_repair_pr", 16, {"pull_number": 17, "head": "a" * 40,
                                   "base": "9" * 40, "checks_verified": True, "repair_cycle": 1},
                                   "github/aws-e/adp/pull/17"),
                            action("operations_repair_merge", 23, {"pull_number": 17, "head": "a" * 40,
                                   "merge_sha": "b" * 40, "before_source_revision": "a" * 40,
                                   "before_definition_revision": "d" * 40, "invocation_sha256":
                                   native_recovery.hashlib.sha256(b"orch:00000000-0000-4000-8000-000000000005").hexdigest()},
                                   "github/aws-e/adp/pull/17"),
                            action("operations_native_release_dispatch", 30, {
                                   "workflow": "fixture-release.yml",
                                   "source_revision": "b" * 40, "dispatch_revision": "c" * 40,
                                   "invocation_sha256": native_recovery.hashlib.sha256(
                                       self.config["invocation_id"].encode()).hexdigest(),
                                   "release_run_id": 502, "release_run_attempt": 1}),
                            action("correlated_workflow_observation", 40, {"run_id": 502,
                                   "run_attempt": 1, "source_revision": "b" * 40}),
                            action("deployment_workflow", 50, {"runtime_verified": True}),
                            action("deployment_verification", 55, {"source_revision": "b" * 40}),
                        ]}
        self.gateway["actions"].insert(0, action("operations_native_release_dispatch", 0,
            {"workflow": "fixture-release.yml", "source_revision": "a" * 40,
             "definition_revision": "d" * 40, "dispatch_revision": "a" * 40,
             "invocation_sha256": native_recovery.hashlib.sha256(self.config["invocation_id"].encode()).hexdigest(),
             "release_run_id": 500, "release_run_attempt": 1}, status="unknown"))
        self.provider_paths = []
        self.provider = {"actions/runs/500/attempts/1": {"id": 500, "run_attempt": 1, "head_sha": "a" * 40,
                                              "event": "workflow_dispatch", "status": "completed", "conclusion": "cancelled",
                                              "display_title": "ADP deployment orch:00000000-0000-4000-8000-000000000005",
                                              "path": ".github/workflows/fixture-release.yml@refs/heads/main",
                                              "repository": {"id": 42}, "created_at": "2026-10-31T00:01:00Z",
                                              "updated_at": "2026-10-31T00:05:00Z"},
                         "actions/runs/500": {"id": 500, "run_attempt": 2, "head_sha": "a" * 40,
                                              "status": "completed", "conclusion": "success", "repository": {"id": 42}},
                         "actions/runs/500/attempts/1/jobs?per_page=100": {
                             "total_count": 1, "jobs": [{"run_id": 500, "name": "deploy", "status": "completed",
                                                         "conclusion": "cancelled",
                                                         "runner_name": "example-runner"}]},
                         "actions/runs/500/attempts/2/jobs?per_page=100": {
                             "total_count": 1, "jobs": [{"run_id": 500, "name": "deploy", "status": "completed",
                                                         "conclusion": "success", "runner_name": "example-runner"}]},
                         "pulls/17": {"number": 17, "merged_at": "2026-10-31T00:22:00Z",
                                     "merge_commit_sha": "b" * 40,
                                     "head": {"sha": "a" * 40, "repo": {"id": 42}},
                                     "base": {"ref": "main", "repo": {"id": 42}}},
                         "actions/runs/501": {"id": 501, "run_attempt": 1, "head_sha": "a" * 40,
                                              "status": "completed", "conclusion": "success", "repository": {"id": 42},
                                              "created_at": "2026-10-31T00:12:00Z",
                                              "run_started_at": "2026-10-31T00:13:00Z"},
                         "commits/" + "a" * 40 + "/check-runs?per_page=100": {
                             "total_count": 1, "check_runs": [{"id": 7, "name": "required / build", "head_sha": "a" * 40,
                                 "status": "completed", "conclusion": "success",
                                 "started_at": "2026-10-31T00:14:00Z", "completed_at": "2026-10-31T00:15:00Z",
                                 "details_url": "https://github.com/aws-e/adp/actions/runs/501/job/7"}]},
                         "actions/runs/502": {"id": 502, "run_attempt": 1, "head_sha": "c" * 40,
                                              "status": "completed", "conclusion": "success", "repository": {"id": 42},
                                              "created_at": "2026-10-31T00:31:00Z", "updated_at": "2026-10-31T00:36:00Z",
                                              "display_title": "ADP deployment orch:00000000-0000-4000-8000-000000000005",
                                              "path": ".github/workflows/fixture-release.yml@refs/heads/main"},
                         "actions/runs/502/attempts/1/jobs?per_page=100": {
                             "total_count": 1, "jobs": [{"name": "deploy", "run_id": 502,
                                  "status": "completed", "conclusion": "success", "runner_name": "example-runner"}]}}

    def read(self, url, authorization, hosts):
        self.assertEqual((authorization, hosts), (self.config["authorization"], self.config["allowed_hosts"]))
        self.assertIn("/operations-fixture-evidence?cycle=2&successor_node_id=", url)
        self.assertIn("&control_renewal=true&worker_operation_id=" + self.config["worker_operation_id"], url)
        return self.gateway, "d" * 64

    def request(self, path):
        self.assertTrue(path.startswith("repos/aws-e/adp/"))
        self.provider_paths.append(path)
        return self.json.dumps(self.provider[path.removeprefix("repos/aws-e/adp/")]).encode()

    def test_human_owned_native_stop_journals_and_reattaches_without_a_second_enrollment(self):
        import native_worker_interruption

        manifest = {"run_id": "123", "run_attempt": "2", "source_revision": "a" * 40,
                    "definition_revision": "d" * 40}
        config = {"fixture_operation": self.config, "gateway": {"node_id": self.config["pilot_node_id"]}}
        fixture = {"fixture_id": "owned-example", "consent_ref": "private-workflow-consent",
                   "native_worker_consent_ref": "private-human-consent",
                   "campaign_run_id": "123", "source_revision": "a" * 40, "definition_revision": "d" * 40,
                   "fixtures": {"workflow": {"run_id": "500", "run_attempt": 1, "dispatch_revision": "a" * 40,
                                            "workflow": ".github/workflows/fixture-release.yml", "job": "deploy",
                                            "display_title": "ADP deployment " + self.config["invocation_id"]}}}
        worker = {"invocation_id": {"S": self.config["invocation_id"]}, "flow_id": {"S": self.config["flow_id"]},
                  "orchestration_node_id": {"S": self.config["node_id"]}, "orchestration_node_attempt": {"N": "2"},
                  "repo": {"S": "aws-e/adp"}, "source_revision": {"S": "a" * 40},
                  "definition_revision": {"S": "d" * 40}, "current_credential_epoch": {"N": "2"},
                  "status": {"S": "active"}}
        calls = []
        stopped = [False]

        def api(method, url, authorization, body=None):
            self.assertEqual(authorization, "Bearer PRIVATE-HUMAN-SESSION")
            calls.append((method, url))
            if method == "GET":
                return 200, {"version": "f" * 64, "binding": {"execution": worker}}
            if method == "PUT":
                self.assertEqual(body, {"expected_version": "f" * 64})
                return 200, {"version": "f" * 64, "operation_id": self.config["worker_operation_id"], "status": "prepared"}
            if method == "POST":
                if not stopped[0]:
                    stopped[0] = True
                    return 202, {"operation_id": self.config["worker_operation_id"], "status": "stop_requested"}
                return 200, {"operation_id": self.config["worker_operation_id"], "expected_version": "f" * 64,
                             "status": "workload_exited", "human": "PRIVATE-HUMAN"}
            self.fail("unexpected human gateway request")

        with tempfile.TemporaryDirectory() as directory:
            journal = Path(directory) / "worker.json"
            invalid = json.loads(json.dumps(worker))
            invalid["orchestration_node_id"] = {"S": "foreign"}
            worker.update(invalid)
            with self.assertRaisesRegex(ValueError, "owned fixture"):
                native_worker_interruption.exercise(config, manifest, fixture, "Bearer PRIVATE-HUMAN-SESSION", journal, api)
            self.assertFalse(journal.exists())
            self.assertEqual([method for method, _ in calls], ["GET"])
            worker["orchestration_node_id"] = {"S": self.config["node_id"]}
            calls.clear()

            def lost_ack(method, *args):
                if method == "POST":
                    raise ValueError("lost acknowledgement")
                return api(method, *args)

            with self.assertRaisesRegex(ValueError, "lost acknowledgement"):
                native_worker_interruption.exercise(config, manifest, fixture, "Bearer PRIVATE-HUMAN-SESSION", journal, lost_ack)
            self.assertTrue(journal.exists())
            self.assertNotIn("PRIVATE-HUMAN-SESSION", journal.read_text())
            self.assertEqual([method for method, _ in calls], ["GET", "PUT"])
            calls.clear()
            result = native_worker_interruption.exercise(config, manifest, fixture, "Bearer PRIVATE-HUMAN-SESSION", journal, api, lambda _: None)
            self.assertEqual([method for method, _ in calls], ["POST", "POST"])
            self.assertEqual(result["scope"], "human-owned-native-worker-exit-request")
            self.assertNotIn("PRIVATE-HUMAN", json.dumps(result))
            calls.clear()
            with self.assertRaisesRegex(ValueError, "bounded polling"):
                native_worker_interruption.exercise(
                    config, manifest, fixture, "Bearer PRIVATE-HUMAN-SESSION", journal,
                    lambda method, url, authorization, body=None: (
                        (202, {"status": "stop_requested", "operation_id": self.config["worker_operation_id"]})
                        if method == "POST" else self.fail("unexpected repeated enrollment")),
                    lambda _: None)
            self.assertEqual(json.loads(journal.read_text())["stop_intent"], True)
            fixture["native_worker_consent_ref"] = "different-human-consent"
            with self.assertRaisesRegex(ValueError, "journal differs"):
                native_worker_interruption.exercise(config, manifest, fixture, "Bearer PRIVATE-HUMAN-SESSION", journal, api)
            self.assertFalse(calls)
            fixture["native_worker_consent_ref"] = "private-human-consent"
            worker["current_credential_epoch"] = {"N": "1"}
            with self.assertRaisesRegex(ValueError, "owned fixture"):
                native_worker_interruption.exercise(config, manifest, fixture, "Bearer PRIVATE-HUMAN-SESSION",
                                                    Path(directory) / "unrenewed.json", api)
            self.assertEqual([method for method, _ in calls], ["GET"])
            calls.clear()
            worker["current_credential_epoch"] = {"N": "2"}
            with self.assertRaisesRegex(ValueError, "human session"):
                native_worker_interruption.exercise(config, manifest, fixture, "Bearer ", journal, api)
            self.assertFalse(calls)
            fixture.pop("native_worker_consent_ref")
            calls.clear()
            with self.assertRaisesRegex(ValueError, "protected fixture|consent"):
                native_worker_interruption.exercise(config, manifest, fixture, "Bearer PRIVATE-HUMAN-SESSION", journal, api)
            self.assertFalse(calls)

    def test_native_worker_stop_to_pinned_repair_entry_point(self):
        from hashlib import sha256
        from unittest.mock import patch

        import native_worker_interruption

        manifest = {"run_id": "123", "run_attempt": "2", "source_revision": "a" * 40,
                    "definition_revision": "d" * 40}
        config = {"fixture_operation": self.config, "gateway": {"node_id": self.config["pilot_node_id"]}}
        fixture = {"fixture_id": "owned-example", "consent_ref": "private-workflow-consent",
                   "native_worker_consent_ref": "private-human-consent",
                   "campaign_run_id": "123", "source_revision": "a" * 40, "definition_revision": "d" * 40,
                   "fixtures": {"workflow": {"run_id": "500", "run_attempt": 1, "dispatch_revision": "a" * 40,
                                            "workflow": ".github/workflows/fixture-release.yml", "job": "deploy",
                                            "display_title": "ADP deployment " + self.config["invocation_id"]}}}
        worker = {"invocation_id": {"S": self.config["invocation_id"]}, "tenant_id": {"S": "private-tenant"},
                  "flow_id": {"S": self.config["flow_id"]}, "orchestration_node_id": {"S": self.config["node_id"]},
                  "orchestration_node_attempt": {"N": "2"}, "current_attempt": {"N": "1"},
                  "workload_binding": {"S": "private-pod"}, "repo": {"S": "aws-e/adp"},
                  "source_revision": {"S": "a" * 40}, "definition_revision": {"S": "d" * 40},
                  "current_credential_epoch": {"N": "2"}, "status": {"S": "active"}}
        operation_id = self.config["worker_operation_id"]
        binding = {"execution": worker}
        receipts = {}
        calls = []
        enrolled = {"operation_id": operation_id, "version": "f" * 64, "binding": binding,
                    "request": {"human": "private-owner"}}
        exited = {"operation_id": operation_id, "expected_version": "f" * 64,
                  "status": "workload_exited", "tenant": "private-tenant",
                  "invocation": self.config["invocation_id"], "human": "private-owner", "binding": binding}

        def human_api(method, url, authorization, body=None):
            calls.append(method)
            self.assertEqual(authorization, "Bearer private-owner-session")
            self.assertIn("/api/activity/invocations/" + self.config["invocation_id"].replace(":", "%3A"), url)
            if method == "GET":
                return 200, {"version": "f" * 64, "binding": binding}
            if method == "PUT":
                receipts["ENROLL"] = enrolled
                return 200, {"operation_id": operation_id, "version": "f" * 64, "status": "prepared"}
            self.assertEqual(body, {"expected_version": "f" * 64})
            if len([call for call in calls if call == "POST"]) == 1:
                return 202, {"operation_id": operation_id, "status": "stop_requested"}
            receipts["EXIT"] = exited
            receipts["RETIRE"] = {"binding": binding, "status": "authority_revoked",
                                  "request": {"operation_id": operation_id, "expected_version": "f" * 64,
                                              "tenant": "private-tenant", "invocation": self.config["invocation_id"],
                                              "human": "private-owner"}}
            return 200, exited

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal = root / "worker-journal.json"
            issued = native_worker_interruption.exercise(config, manifest, fixture, "Bearer private-owner-session",
                                                         journal, human_api, lambda _: None)
            self.assertEqual(calls, ["GET", "PUT", "POST", "POST"])
            self.assertNotIn("private-owner-session", journal.read_text())
            self.assertEqual(issued["exit_sha256"], sha256(json.dumps(exited, sort_keys=True).encode()).hexdigest())
            self.gateway["worker_exit"] = {"worker_report_sha256": self.gateway["continuation"]["worker_report_sha256"],
                                           "operation_sha256": issued["operation_sha256"],
                                           "source_revision": self.config["source_revision"],
                                           "definition_revision": self.config["definition_revision"],
                                           "retired_at": "2026-10-31T00:10:00+00:00",
                                           "exit_sha256": issued["exit_sha256"]}
            for filename, payload in (("config", config), ("manifest", manifest), ("fixture", fixture)):
                location = root / (filename + ".json")
                location.write_text(json.dumps(payload))
                location.chmod(0o600)
            original = self.module.observe
            output = root / "native.json"
            with patch.object(self.module, "observe", side_effect=lambda operation: original(operation, self.read, self.request)):
                self.assertEqual(self.module.main(["--config", str(root / "config.json"),
                                                   "--manifest", str(root / "manifest.json"),
                                                   "--fixture-config", str(root / "fixture.json"),
                                                   "--output", str(output)]), 0)
            evidence = json.loads(output.read_text())
            self.assertEqual(evidence["worker_exit_sha256"], issued["exit_sha256"])
            self.assertEqual(evidence["merge_sha"], self.config["merge_sha"])
            self.assertNotIn("private-owner-session", output.read_text())

    def test_worker_exit_must_match_exact_operation_and_report(self):
        for edit in (
            lambda item: item.update(worker_exit=None),
            lambda item: item["worker_exit"].update(worker_report_sha256="0" * 64),
            lambda item: item["worker_exit"].update(operation_sha256="0" * 64),
            lambda item: item["worker_exit"].update(exit_sha256="not-a-digest"),
            lambda item: item["worker_exit"].update(source_revision="f" * 40),
            lambda item: item["worker_exit"].update(definition_revision="f" * 40),
        ):
            changed = self.json.loads(self.json.dumps(self.gateway))
            edit(changed)
            with self.assertRaisesRegex(ValueError, "native fixture operation"):
                self.module.observe(self.config, lambda *_: (changed, "d" * 64), self.request)
        for retired_at in ("2026-10-30T23:59:00+00:00", "2026-10-31T00:16:00+00:00"):
            changed = self.json.loads(self.json.dumps(self.gateway))
            changed["worker_exit"]["retired_at"] = retired_at
            with self.subTest(retired_at=retired_at), self.assertRaisesRegex(ValueError, "repair window"):
                self.module.observe(self.config, lambda *_: (changed, "d" * 64), self.request)
        changed = {**self.config, "worker_operation_id": "00000000-0000-4000-8000-000000000009"}
        with self.assertRaisesRegex(ValueError, "native fixture operation"):
            self.module.observe(changed, lambda *_: (self.gateway, "d" * 64), self.request)

    def test_scoped_native_repair_provider_and_successor_correlate_without_pass_flag(self):
        result = self.module.observe(self.config, self.read, self.request)
        self.assertEqual(result["scope"], "independent-native-fixture-repair-observation")
        self.assertEqual(result["merge_sha"], "b" * 40)
        self.assertEqual(result["credential_epoch"], 2)
        self.assertNotIn("qualified", result)
        self.assertNotIn("private-test-value", self.json.dumps(result))
        self.assertIsNone(self.gateway["actions"][7]["observed_at"])
        self.assertEqual(self.gateway["actions"][7]["fields"]["base"], "9" * 40)
        self.assertIn("repos/aws-e/adp/actions/runs/500/attempts/1", self.provider_paths)

    def test_missing_chain_action_refuses_native_recovery(self):
        self.gateway["actions"] = [action for action in self.gateway["actions"]
                                   if action["kind"] != "deployment_verification"]
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            self.module.observe(self.config, self.read, self.request)

    def test_reordered_repair_stages_refuse_native_recovery(self):
        self.gateway["actions"][1]["created_at"], self.gateway["actions"][2]["created_at"] = (
            self.gateway["actions"][2]["created_at"], self.gateway["actions"][1]["created_at"])
        with self.assertRaisesRegex(ValueError, "sequence is incomplete"):
            self.module.observe(self.config, self.read, self.request)

    def test_foreign_native_chain_refuses_provider_read(self):
        self.gateway["flow_id"] = "00000000-0000-4000-8000-000000000099"
        with self.assertRaisesRegex(ValueError, "not verified"):
            self.module.observe(self.config, self.read, self.request)
        self.assertEqual(self.provider_paths, [])

    def test_replayed_repair_stage_refuses_native_recovery(self):
        import copy

        self.gateway["actions"].append(copy.deepcopy(self.gateway["actions"][1]))
        with self.assertRaisesRegex(ValueError, "sequence is incomplete"):
            self.module.observe(self.config, self.read, self.request)

    def test_unrelated_successor_refuses_native_recovery(self):
        self.gateway["successor"]["node_id"] = "00000000-0000-4000-8000-000000000099"
        with self.assertRaisesRegex(ValueError, "non-pilot successor"):
            self.module.observe(self.config, self.read, self.request)

    def test_scn02_fixed_order_recovery_and_foreign_or_circular_refusal(self):
        import recovery_scenario

        observe = lambda config: self.module.observe(config, self.read, self.request)
        witness, scenario = recovery_scenario.evaluate(self.config, observe)
        self.assertEqual((scenario["scenario_id"], scenario["outcome"]), ("SCN-02", "pass"))
        self.assertEqual(scenario, recovery_scenario.receipt(witness))
        self.assertNotIn("authorization", self.json.dumps(scenario))
        self.assertNotIn("private-test-value", self.json.dumps(scenario))
        for field, value in (("worker_exit_sha256", None), ("credential_epoch", 1),
                             ("successor_node_sha256", "0" * 64)):
            changed = {**witness, field: value}
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "scenario"):
                recovery_scenario.evaluate(self.config, lambda _: changed)
        with self.assertRaisesRegex(ValueError, "scenario"):
            recovery_scenario.evaluate({**self.config, "successor_node_id": self.config["pilot_node_id"]},
                                       lambda _: witness)
        self.gateway["successor"]["node_id"] = self.config["pilot_node_id"]
        with self.assertRaises(ValueError):
            recovery_scenario.evaluate(self.config, observe)

    def test_missing_foreign_queued_ci_replayed_and_self_successor_refuse(self):
        import copy
        for value, field, changed in (
            (self.gateway["successor"], "node_id", self.config["pilot_node_id"]),
            (self.gateway["continuation"], "worker_report_sha256", "0"),
            (self.gateway["continuation"], "claim_generation_advanced", False),
            (self.gateway["credential_renewal"], "credential_epoch", 1),
            (self.gateway["credential_renewal"], "worker_report_sha256", "0" * 64),
            (self.gateway["credential_renewal"], "rotation_sha256", "0"),
            (self.gateway["actions"][0]["fields"], "release_run_id", 999),
            (self.gateway["actions"][0]["fields"], "release_run_attempt", 2),
            (self.gateway["actions"][0]["fields"], "invocation_sha256", "0" * 64),
            (self.gateway["actions"][9]["fields"], "release_run_id", 999),
            (self.gateway["actions"][9]["fields"], "release_run_attempt", 2),
            (self.gateway["actions"][9]["fields"], "invocation_sha256", "0" * 64),
            (self.gateway["actions"][7]["fields"], "head", "f" * 40),
            (self.gateway["actions"][8]["fields"], "invocation_sha256", "0" * 64),
            (self.gateway["actions"][9]["fields"], "source_revision", "a" * 40),
            (self.provider["actions/runs/501"], "run_started_at", "2026-10-31T00:00:00Z"),
            (self.provider["actions/runs/501"], "run_started_at", "2026-10-31T00:23:00Z"),
            (self.provider["pulls/17"], "merged_at", None),
            (self.provider["pulls/17"], "merged_at", "2026-10-31T00:31:00Z"),
            (self.gateway["actions"][8], "created_at", "2026-10-31T00:19:00Z"),
            (self.provider["actions/runs/500"], "run_attempt", 1),
            (self.provider["actions/runs/500"], "run_attempt", 3),
            (self.provider["actions/runs/500"], "head_sha", "f" * 40),
            (self.provider["actions/runs/500/attempts/2/jobs?per_page=100"]["jobs"][0], "conclusion", "cancelled"),
            (self.provider["actions/runs/500/attempts/1"], "display_title", "DevLake fixture owned-example"),
            (self.provider["actions/runs/500/attempts/1"], "conclusion", "success"),
            (self.provider["actions/runs/500/attempts/1/jobs?per_page=100"]["jobs"][0], "conclusion", "success"),
            (self.provider["actions/runs/500/attempts/1"], "created_at", "2026-10-30T00:01:00Z"),
            (self.provider["actions/runs/502"], "updated_at", "2026-10-31T00:45:00Z"),
            (self.provider["pulls/17"]["base"], "ref", "foreign"),
            (self.provider["pulls/17"]["head"]["repo"], "id", 99),
            (self.provider["commits/" + "a" * 40 + "/check-runs?per_page=100"]["check_runs"][0],
             "details_url", "https://foreign.example/aws-e/adp/actions/runs/501/job/7"),
            (self.provider["actions/runs/502"], "display_title", "DevLake fixture owned-example"),
            (self.provider["commits/" + "a" * 40 + "/check-runs?per_page=100"]["check_runs"][0],
             "conclusion", "failure"),
        ):
            original = value[field]
            value[field] = changed
            with self.subTest(field=field, changed=changed), self.assertRaises(ValueError):
                self.module.observe(self.config, self.read, self.request)
            value[field] = original
        changed = copy.deepcopy(self.config)
        changed["successor_node_id"] = changed["pilot_node_id"]
        with self.assertRaisesRegex(ValueError, "pins"):
            self.module.observe(changed, self.read, self.request)
        changed = copy.deepcopy(self.config)
        changed["definition_revision"] = "f" * 40
        with self.assertRaisesRegex(ValueError, "native fixture operation|correlated|disconnected"):
            self.module.observe(changed, self.read, self.request)
        changed = copy.deepcopy(self.config)
        changed["failed_run_id"] = changed["release_run_id"]
        with self.assertRaisesRegex(ValueError, "failed workflow|workflow loss"):
            self.module.observe(changed, self.read, self.request)

    def test_provider_second_precision_preserves_dispatch_chronology(self):
        failed = self.gateway["actions"][0]
        release = self.gateway["actions"][9]
        failed["created_at"] = "2026-10-31T00:01:00.250000Z"
        release["created_at"] = "2026-10-31T00:30:00.250000Z"
        deployed = self.provider["actions/runs/502"]
        deployed["created_at"] = "2026-10-31T00:30:00Z"
        self.assertEqual(self.module.observe(self.config, self.read, self.request)["merge_sha"], "b" * 40)
        release["created_at"] = "2026-10-31T00:31:00.250000Z"
        with self.assertRaisesRegex(ValueError, "timeline"):
            self.module.observe(self.config, self.read, self.request)
        release["created_at"] = "2026-10-31T00:30:00.250000Z"
        failed["created_at"] = "2026-10-31T00:02:00.250000Z"
        with self.assertRaisesRegex(ValueError, "workflow loss"):
            self.module.observe(self.config, self.read, self.request)

    def test_ambiguous_or_unpinned_release_actions_refuse(self):
        import copy

        initial = copy.deepcopy(self.gateway["actions"][0])
        self.gateway["actions"].insert(1, initial)
        with self.assertRaisesRegex(ValueError, "not correlated"):
            self.module.observe(self.config, self.read, self.request)
        self.gateway["actions"].pop(1)
        for index in (0, 9):
            action = self.gateway["actions"][index]
            original = action["fields"].pop("release_run_id")
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, "correlated|missing or ambiguous"):
                self.module.observe(self.config, self.read, self.request)
            action["fields"]["release_run_id"] = original

    def test_protected_pre_soak_cli_refuses_missing_pins_before_provider_read(self):
        from unittest.mock import patch

        root = SOURCE.parent
        workflow = (root.parents[3] / ".github/workflows/devlake-poc-qualify.yml").read_text()
        fixture_steps = workflow.split("  fixture-recovery:", 1)[1].split("  window-00:", 1)[0]
        self.assertLess(fixture_steps.index("--preflight"), fixture_steps.index("fixture_recovery.py"))
        self.assertLess(fixture_steps.index("fixture_recovery.py"), fixture_steps.index("native-recovery.json"))
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            manifest = directory / "manifest.json"
            config = directory / "config.json"
            output = directory / "observation.json"
            fixture_path = directory / "fixture.json"
            fixture = {"campaign_run_id": "123", "source_revision": "a" * 40,
                       "definition_revision": "d" * 40, "native_worker_consent_ref": "private-owner-consent",
                       "fixtures": {"workflow": {
                           "run_id": "500", "run_attempt": 1, "dispatch_revision": "a" * 40,
                           "workflow": ".github/workflows/fixture-release.yml", "job": "deploy",
                           "display_title": "ADP deployment " + self.config["invocation_id"]}}}
            fixture_path.write_text(self.json.dumps(fixture))
            fixture_path.chmod(0o600)
            pins = {"run_id": "123", "run_attempt": "2", "source_revision": "a" * 40,
                    "definition_revision": "d" * 40}
            manifest.write_text(self.json.dumps(pins))
            manifest.chmod(0o600)
            source = {"gateway": {"node_id": self.config["pilot_node_id"]}, "fixture_operation": self.config}

            def write_config():
                config.write_text(self.json.dumps(source))
                config.chmod(0o600)

            write_config()
            original = self.module.observe
            with patch.object(self.module, "observe", side_effect=lambda operation: original(operation, self.read, self.request)) as observe:
                self.assertEqual(self.module.main(["--config", str(config), "--manifest", str(manifest), "--fixture-config", str(fixture_path), "--preflight"]), 0)
                observe.assert_not_called()
                self.assertEqual(self.module.main(["--config", str(config), "--manifest", str(manifest),
                                                   "--fixture-config", str(fixture_path), "--output", str(output)]), 0)
                self.assertEqual(self.json.loads(output.read_text())["scope"], "independent-native-fixture-repair-observation")
                self.assertNotIn("private-test-value", output.read_text())
                source["fixture_operation"] = {**self.config, "campaign_run_attempt": "3"}
                write_config()
                with patch("sys.stderr"):
                    self.assertEqual(self.module.main(["--config", str(config), "--manifest", str(manifest), "--fixture-config", str(fixture_path), "--preflight"]), 1)
                source["fixture_operation"] = {**self.config, "url": "http://gateway.example.invalid"}
                write_config()
                with patch("sys.stderr"):
                    self.assertEqual(self.module.main(["--config", str(config), "--manifest", str(manifest), "--fixture-config", str(fixture_path), "--preflight"]), 1)
                source["fixture_operation"] = self.config
                write_config()
                for field, value in (("run_id", "999"), ("run_attempt", 2),
                                     ("workflow", ".github/workflows/foreign.yml"),
                                     ("display_title", "ADP deployment orch:00000000-0000-4000-8000-000000000006")):
                    original = fixture["fixtures"]["workflow"][field]
                    fixture["fixtures"]["workflow"][field] = value
                    fixture_path.write_text(self.json.dumps(fixture))
                    with self.subTest(field=field), patch("sys.stderr"):
                        self.assertEqual(self.module.main(["--config", str(config), "--manifest", str(manifest),
                                                            "--fixture-config", str(fixture_path), "--preflight"]), 1)
                    fixture["fixtures"]["workflow"][field] = original
                self.assertEqual(observe.call_count, 1)


SCENARIO_CASES = {
    "freshness_and_bounds": (
        (FreshnessWindowTests, "test_freshness_and_bounds"),
        (FreshnessTests, "test_nearest_rank_uses_nineteenth_of_all_twenty_updates"),
        (FreshnessWindowTests, "test_missing_update_blocks_final_readback"),
        (FreshnessWindowTests, "test_interrupted_report_write_resumes_exact_original_checkpoint"),
        (FreshnessQualificationTests, "test_changed_admitted_pins_refuse_readback"),
    ),
    "integrated_recovery": (
        (RecoveryWindowTests, "test_integrated_recovery"),
        (RecoveryWindowTests, "test_missing_source_blocks_qualification_without_masking_failed_finalization"),
        (RecoveryWindowTests, "test_missing_or_failed_recovery_does_not_qualify"),
        (RecoveryWindowTests, "test_revoked_work_and_off_mode_failure_are_rejected"),
        (RecoveryWindowTests, "test_changed_report_or_frozen_inventory_rejects_readback"),
    ),
    "compatibility_recovery": (
        (CompatibilityWindowTests, "test_compatibility_recovery"),
        (CompatibilityWindowTests, "test_missing_migration_receipt_never_passes"),
        (CompatibilityWindowTests, "test_incompatible_schema_worker_ddl_and_rollback_are_rejected"),
        (CompatibilityWindowTests, "test_changed_pins_and_report_refuse_readback"),
    ),
    "end_to_end_isolation": (
        (IsolationWindowTests, "test_end_to_end_isolation"),
        (IsolationWindowTests, "test_missing_storage_denial_cannot_pass"),
        (IsolationWindowTests, "test_forged_route_revocation_and_private_publication_are_rejected"),
        (IsolationWindowTests, "test_changed_policy_pin_or_report_refuses_readback"),
    ),
}


def _offline_scenario(name):
    cases = SCENARIO_CASES[name]
    suite = unittest.TestSuite(case(method) for case, method in cases)
    result = unittest.TestResult()
    suite.run(result)
    if (result.testsRun != len(cases) or result.failures or result.errors or result.skipped or
            result.expectedFailures or result.unexpectedSuccesses):
        raise AssertionError("S07 offline scenario did not pass every required assertion")


def test_freshness_and_bounds():
    _offline_scenario("freshness_and_bounds")


def test_integrated_recovery():
    _offline_scenario("integrated_recovery")


def test_compatibility_recovery():
    _offline_scenario("compatibility_recovery")


def test_end_to_end_isolation():
    _offline_scenario("end_to_end_isolation")


class S07SelectorContractTest(unittest.TestCase):
    def test_mapped_selectors_execute_distinct_offline_oracles(self):
        for selector in (test_freshness_and_bounds, test_integrated_recovery,
                         test_compatibility_recovery, test_end_to_end_isolation):
            with self.subTest(selector=selector.__name__):
                selector()

    def test_failed_or_skipped_oracle_refuses_selector(self):
        from unittest import mock

        for replacement in (lambda self: self.fail("changed recovery oracle"),
                            lambda self: self.skipTest("not executed")):
            with (self.subTest(replacement=replacement),
                  mock.patch.object(RecoveryWindowTests, "test_integrated_recovery", replacement),
                  self.assertRaisesRegex(AssertionError, "did not pass every required assertion")):
                test_integrated_recovery()


class CorrelatedRecoverySourceTests(unittest.TestCase):
    def test_native_repair_and_sealed_recovery_qualify_original_three_criteria(self):
        from unittest.mock import patch

        native_fixture = NativeRepairReadbackTests("runTest")
        native_fixture.setUp()
        try:
            import native_source
            import resume_campaign

            real_collect = native_source.collect
            plan_path = SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
            plan = json.loads(plan_path.read_bytes())
            for criterion_id, sample_class in (("S07-AC-02", RecoveryWindowTests),
                                               ("S07-AC-03", CompatibilityWindowTests),
                                               ("S07-AC-04", IsolationWindowTests)):
                sample = sample_class("runTest")
                sample.setUp()
                try:
                    sample.revision = native_fixture.config["source_revision"]
                    sample.launch["revision"] = sample.revision
                    sample.write_private(sample.pilot / "launch.json", sample.launch)
                    for window in range(12):
                        sample.run_at(window)
                    pins = {"source_revision": sample.revision,
                            "definition_revision": native_fixture.config["definition_revision"],
                            "run_id": "123", "run_attempt": "2",
                            "component_digests": {name: "c" * 64 for name in VERIFY.COMPONENTS}}
                    manifest = {**pins, "campaign_id": "pilot-fixture",
                                "requirements": [{"issue_number": 8888, "body_sha256": "e" * 64}],
                                "launch": sample.launch,
                                "acceptance_mapping_sha256": hashlib.sha256(plan_path.read_bytes()).hexdigest()}
                    manifest_path = sample.pilot / "manifest.json"
                    sample.write_private(manifest_path, manifest)
                    state = resume_campaign._read_private(sample.pilot / "checkpoint.json", "checkpoint")
                    report = resume_campaign._read_private(sample.pilot / "report.json", "report")
                    checkpoint = {"window_count": 12, **resume_campaign._readback_fingerprints(state, report),
                                  "operation_id_sha256": hashlib.sha256(b"timed-soak-operation-1").hexdigest()}
                    mapping_selection = {"source_revision": sample.revision,
                                         "mapping_sha256": manifest["acceptance_mapping_sha256"]}
                    mapping_digest = hashlib.sha256(json.dumps(
                        mapping_selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                    gateway = {"node_id": native_fixture.config["pilot_node_id"],
                               "window_started_at": sample.launch["planned_start_at"],
                               "window_ended_at": sample.launch["workflow_until"]}
                    config = {**pins, "observer_revision": sample.revision, "dispatch_revision": "c" * 40,
                              "requirements": manifest["requirements"], "gateway": gateway,
                              "acceptance_mapping_sha256": manifest["acceptance_mapping_sha256"],
                              "fixture_operation": native_fixture.config}
                    measurements = []

                    def measure(*arguments):
                        result = real_collect(
                            *arguments, workflow=lambda _: {"window_count": 12},
                            flow=lambda _: {"accepted_mapping_sha256": mapping_digest,
                                            "accepted_requirements_sha256": hashlib.sha256(json.dumps(
                                                [(8888, "e" * 64)], separators=(",", ":")).encode()).hexdigest()},
                            checkpoint=lambda *_: checkpoint,
                            authority=lambda *_: {"scope": "independent-authority-readback"},
                            repair=lambda operation: native_fixture.module.observe(
                                operation, native_fixture.read, native_fixture.request),
                            requirements=lambda *_: {"scope": "pinned-requirements-readback", "issue_count": 1,
                                                     "snapshot_sha256": "e" * 64},
                            mapping=lambda *_: {"scope": "pinned-acceptance-mapping-readback",
                                                "source_revision": sample.revision,
                                                "mapping_sha256": manifest["acceptance_mapping_sha256"],
                                                "criterion_count": 49, "pilot_criterion_count": 46,
                                                "selector_count": 39, "selectors_sha256": "a" * 64,
                                                "plan_binding_sha256": mapping_digest})
                        measurements.append(result)
                        return result

                    config_path = sample.pilot / "native.json"
                    sample.write_private(config_path, config)
                    output = sample.pilot / "source.json"
                    row = next(row for row in plan["criteria"] if row["criterion_id"] == criterion_id)
                    with (self.subTest(criterion_id=criterion_id),
                          patch.object(native_source, "collect", side_effect=measure),
                          patch.object(resume_campaign, "_clock", return_value=sample.start + timedelta(hours=49))):
                        self.assertEqual(native_source.main([
                            "--config", str(config_path), "--manifest", str(manifest_path),
                            "--root", str(sample.root), "--revision", sample.revision,
                            "--criterion-id", criterion_id, "--plan", str(plan_path),
                            "--output", str(output)]), 0)
                    receipt = json.loads(output.read_bytes())
                    self.assertEqual(len(measurements), 1)
                    native = measurements[0]
                    self.assertEqual(native["scope"], "live-source-measurement")
                    self.assertEqual({field: native[field] for field in pins}, pins)
                    self.assertNotIn("dispatch_revision", native)
                    self.assertEqual(receipt["observations"]["native_recovery"]["qualification"]["status"], "pass")
                    raw = {"native": json.dumps(native).encode(), "criterion": output.read_bytes()}
                    manifest["native_receipt"] = {"ref": "native", "sha256": hashlib.sha256(raw["native"]).hexdigest()}
                    manifest["criteria"] = {criterion_id: {"ref": "criterion",
                                                            "sha256": hashlib.sha256(raw["criterion"]).hexdigest()}}
                    result = VERIFY._criterion_document(manifest, {criterion_id: row},
                                                        lambda reference: raw[reference], "pilot")
                    self.assertEqual(result["criteria"][criterion_id]["outcome"], "pass")
                    if criterion_id == "S07-AC-02":
                        for field in pins:
                            for change in ("missing", "foreign"):
                                mismatched = json.loads(json.dumps(native))
                                if change == "missing":
                                    del mismatched[field]
                                else:
                                    mismatched[field] = "foreign-pin"
                                with (self.subTest(field=field, change=change),
                                      patch.object(resume_campaign, "_clock", return_value=sample.start + timedelta(hours=49)),
                                      self.assertRaisesRegex(ValueError, "differs from campaign pins")):
                                    native_source.recovery_criterion(
                                        manifest, config, sample.root, manifest_path, row, measure=lambda *_: mismatched)
                        broken = json.loads(json.dumps(native))
                        broken["observations"]["checkpoint"]["report_sha256"] = "0" * 64
                        with (patch.object(native_source, "collect", return_value=broken),
                              patch.object(resume_campaign, "_clock", return_value=sample.start + timedelta(hours=49))):
                            self.assertEqual(native_source.main([
                                "--config", str(config_path), "--manifest", str(manifest_path),
                                "--root", str(sample.root), "--revision", sample.revision,
                                "--criterion-id", criterion_id, "--plan", str(plan_path),
                                "--output", str(output)]), 1)
                        self.assertEqual(output.read_bytes(), raw["criterion"])
                        missing = json.loads(raw["criterion"])
                        del missing["observations"]["native_recovery"]["qualification"]["report_sha256"]
                        raw["criterion"] = json.dumps(missing).encode()
                        manifest["criteria"][criterion_id]["sha256"] = hashlib.sha256(raw["criterion"]).hexdigest()
                        with self.assertRaisesRegex(ValueError, "not correlated"):
                            VERIFY._criterion_document(manifest, {criterion_id: row},
                                                       lambda reference: raw[reference], "pilot")
                        raw["criterion"] = output.read_bytes()
                        manifest["criteria"][criterion_id]["sha256"] = hashlib.sha256(raw["criterion"]).hexdigest()
                    import io
                    import zipfile
                    import source_reader

                    manifest["criteria"][criterion_id]["ref"] = "200"
                    bindings = {name: {"workflow": ".github/workflows/approved-source.yml",
                                       "job": "observe", "artifact": name + "-{run_id}-{run_attempt}",
                                       "dispatch_revision": "d" * 40}
                                for name in (criterion_id, "native", "providers")}
                    bindings[criterion_id]["workflow"] = ".github/workflows/devlake-poc-native-source.yml"
                    bindings[criterion_id]["artifact"] = "devlake-criterion-" + criterion_id + "-{run_id}-{run_attempt}"
                    bindings["providers"].update(
                        workflow=".github/workflows/devlake-poc-provider-profile.yml",
                        artifact="devlake-provider-profile-{run_id}-{run_attempt}")

                    def github(path):
                        prefix = "repos/aws-e/adp/actions/"
                        if path == prefix + "artifacts/200/zip":
                            stream = io.BytesIO()
                            with zipfile.ZipFile(stream, "w") as bundle:
                                bundle.writestr("observation.json", raw["criterion"])
                            return stream.getvalue()
                        if path == prefix + "artifacts/200":
                            return json.dumps({"name": "devlake-criterion-" + criterion_id + "-201-1",
                                               "expired": False,
                                               "workflow_run": {"id": 201, "head_sha": "d" * 40}}).encode()
                        if path == prefix + "runs/201":
                            return json.dumps({"id": 201, "head_sha": "d" * 40, "run_attempt": 1,
                                               "event": "workflow_dispatch", "conclusion": "success",
                                               "path": ".github/workflows/devlake-poc-native-source.yml@refs/heads/main"}).encode()
                        if path == prefix + "runs/201/attempts/1/jobs?per_page=100":
                            return json.dumps({"total_count": 1, "jobs": [{"name": "observe",
                                               "run_id": 201, "runner_name": "protected-runner",
                                               "conclusion": "success"}]}).encode()
                        self.fail("unexpected protected source read")

                    reader = source_reader.approved_reader(manifest, {"criteria": [row]}, bindings, request=github)
                    self.assertEqual(reader("200"), raw["criterion"])
                finally:
                    sample.doCleanups()
        finally:
            native_fixture.doCleanups()
