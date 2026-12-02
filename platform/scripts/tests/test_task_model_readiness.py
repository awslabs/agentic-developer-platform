"""No live API or paid probes: verify exact proof, bounded refusal and resume."""

import importlib.util
import json
import tempfile
import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("task_model_readiness", Path(__file__).parents[1] / "task_model_readiness.py")
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)
NOW = datetime(2026, 11, 30, 15, tzinfo=UTC)
MODEL = "global.anthropic.claude-opus-5-5"
CONTRACT = helper.local_contract()
IMAGE = "111111111111.dkr.ecr.us-east-1.amazonaws.com/adp-agent-runtime@sha256:" + "a" * 64


def snapshot(proven=False):
    key = {"account_id": "111111111111", "region": "us-east-1", "model_id": MODEL}
    value = {
        "observed_at": NOW.isoformat(),
        "account": "111111111111",
        "region": "us-east-1",
        "contract": CONTRACT,
        "default_model": MODEL,
        "selected_models": [MODEL],
        "registered_models": [MODEL],
        "required_keys": [key],
        "evidence": [],
        "destinations": [{"id": "destination", **key}],
        "probe_config": {
            "reason": None,
            "enabled": True,
            "max_slots": 1,
            "budget_usd": "0.30",
            "attempt_budget_usd": "0.30",
            "model_allowlist": [MODEL],
            "evidence_ttl_hours": 48,
        },
        "cycle": None,
    }
    if proven:
        value["evidence"] = [
            {
                **key,
                **{k: v for k, v in CONTRACT.items() if k != "persona"},
                "outcome": "proven",
                "provider_request_id_present": True,
                "verified_at": (NOW - timedelta(hours=1)).isoformat(),
                "expires_at": (NOW + timedelta(hours=47)).isoformat(),
            }
        ]
    return value


def cronjob():
    return {
        "metadata": {"uid": "cron-uid"},
        "spec": {
            "suspend": False,
            "jobTemplate": {
                "spec": {
                    "backoffLimit": 0,
                    "parallelism": 1,
                    "completions": 1,
                    "activeDeadlineSeconds": 900,
                    "template": {
                        "metadata": {"labels": {"app.kubernetes.io/name": "agent-scaledjob"}},
                        "spec": {
                            "serviceAccountName": "persona-model-probe-sa",
                            "restartPolicy": "Never",
                            "containers": [
                                {
                                    "name": "persona-model-probe",
                                    "image": IMAGE,
                                    "command": ["node", "/app/dist/invocability-probe/index.js"],
                                    "env": [{"name": "ADP_PERSONA_MODEL_PROBE_ENABLED", "value": "true"}],
                                    "securityContext": {"readOnlyRootFilesystem": True},
                                }
                            ],
                        },
                    },
                }
            },
        },
    }


class EvidenceTests(unittest.TestCase):
    def test_fresh_exact_proof_is_ready_even_if_renewal_is_explicitly_off(self):
        value = snapshot(True)
        value["probe_config"].update(reason="disabled", enabled=False)
        self.assertEqual(helper.evaluate(value, CONTRACT, NOW)["status"], "ready")

    def test_expiry_is_inclusive_and_generic_sdk_proof_never_certifies_task(self):
        for changes in (
            {"expires_at": NOW.isoformat()},
            {"compatibility_class": "claude-agent-sdk"},
            {"harness_contract_revision": "task-messages-v1"},
            {"request_shape_sha256": "0" * 64},
            {"provider_request_id_present": False},
            {"outcome": "error"},
            {"model_id": "another-model"},
        ):
            with self.subTest(changes=changes):
                value = snapshot(True)
                value["evidence"][0].update(changes)
                self.assertEqual(helper.evaluate(value, CONTRACT, NOW)["status"], "incomplete")

    def test_required_key_cannot_expand_beyond_configured_platform_default(self):
        value = snapshot(True)
        value["required_keys"].append(dict(value["required_keys"][0], region="us-west-2"))
        with self.assertRaisesRegex(ValueError, "supervisor_model_inventory_unavailable"):
            helper.evaluate(value, CONTRACT, NOW)

    def test_operator_allowlist_and_explicit_controls_are_respected(self):
        for change, reason in [
            ({"reason": "zero_budget"}, "supervisor_model_probe_zero_budget"),
            ({"model_allowlist": ["openai.gpt-6-luna"]}, "supervisor_model_probe_allowlist_excludes_selection"),
            ({"attempt_budget_usd": "0.31"}, "supervisor_model_probe_cycle_budget_exhausted"),
        ]:
            value = snapshot()
            value["probe_config"].update(change)
            self.assertEqual(helper.evaluate(value, CONTRACT, NOW)["reason"], reason)

    def test_daily_cycle_is_shared_and_started_or_indeterminate_reservations_count(self):
        for status in ("reserved", "started", "completed", "indeterminate"):
            value = snapshot()
            value["cycle"] = {
                "status": "active",
                "max_slots": 1,
                "budget_usd": "0.30",
                "reserved_usd": "0.30",
                "expires_at": (NOW + timedelta(hours=1)).isoformat(),
                "slot_status_counts": {status: 1},
            }
            self.assertEqual(helper.evaluate(value, CONTRACT, NOW)["reason"], "supervisor_model_probe_cycle_budget_exhausted")


class ManifestTests(unittest.TestCase):
    def test_only_supervisor_selector_is_added_to_original_nonretrying_template(self):
        source = cronjob()
        before = deepcopy(source)
        job = helper.job_manifest(source, {"source_sha": "b" * 40, "worker_image": IMAGE}, "job", "operation")
        self.assertEqual(source, before)
        spec = job["spec"]
        self.assertEqual(spec["ttlSecondsAfterFinished"], 86400)
        self.assertEqual((spec["parallelism"], spec["completions"], spec["backoffLimit"], spec["activeDeadlineSeconds"]), (1, 1, 0, 900))
        container = spec["template"]["spec"]["containers"][0]
        self.assertEqual(container["env"][-1], {"name": "ADP_TASK_PROBE_PERSONA", "value": helper.PERSONA})
        self.assertEqual(container["securityContext"], {"readOnlyRootFilesystem": True})
        self.assertEqual(spec["template"]["metadata"]["labels"], source["spec"]["jobTemplate"]["spec"]["template"]["metadata"]["labels"])

    def test_job_ttl_is_bounded_without_changing_cronjob_or_extending_shorter_retention(self):
        for previous, expected in [(3600, 3600), (172800, 86400)]:
            source = cronjob()
            source["spec"]["jobTemplate"]["spec"]["ttlSecondsAfterFinished"] = previous
            job = helper.job_manifest(source, {"source_sha": "b" * 40, "worker_image": IMAGE}, "job", "operation")
            self.assertEqual(job["spec"]["ttlSecondsAfterFinished"], expected)
            self.assertEqual(source["spec"]["jobTemplate"]["spec"]["ttlSecondsAfterFinished"], previous)

    def test_explicit_scheduler_or_local_off_is_never_overridden(self):
        for change in ("suspended", "local_off", "retry", "image"):
            source = cronjob()
            if change == "suspended":
                source["spec"]["suspend"] = True
            if change == "local_off":
                source["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = "false"
            if change == "retry":
                source["spec"]["jobTemplate"]["spec"]["backoffLimit"] = 1
            if change == "image":
                source["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["image"] = "mutable:latest"
            with self.subTest(change=change), self.assertRaises(ValueError):
                helper.job_manifest(source, {"source_sha": "b" * 40, "worker_image": IMAGE}, "job", "op")

    def test_lost_create_ack_adopts_only_exact_original_binding_and_runtime(self):
        record = {"source_sha": "b" * 40, "worker_image": IMAGE}
        original = helper.job_manifest(cronjob(), record, "job", "operation")
        original["metadata"]["uid"] = "job-uid"
        attempt = {"name": "job", "operation": "operation", "cronjob_uid": "cron-uid", "deadline_seconds": 900}
        self.assertEqual(helper.recover_created_job(original, attempt, record), "job-uid")
        for change in ("source", "cronjob", "nonce", "image", "sa", "persona", "retry"):
            job = deepcopy(original)
            pod = job["spec"]["template"]["spec"]
            if change in ("source", "cronjob", "nonce"):
                key = {"source": "installation-source", "cronjob": "source-cronjob-uid", "nonce": "probe-operation"}[change]
                job["metadata"]["annotations"]["adp.aws-e.io/" + key] = "changed"
            if change == "image":
                pod["containers"][0]["image"] = "unrelated@sha256:" + "d" * 64
            if change == "sa":
                pod["serviceAccountName"] = "unrelated-sa"
            if change == "persona":
                pod["containers"][0]["env"][-1]["value"] = "agent-task-investigator"
            if change == "retry":
                job["spec"]["backoffLimit"] = 1
            with self.subTest(change=change), self.assertRaises(ValueError):
                helper.recover_created_job(job, attempt, record)
        with self.assertRaisesRegex(ValueError, "creation_unconfirmed"):
            helper.recover_created_job(None, attempt, record)


class InstallerTests(unittest.TestCase):
    def run_case(self, snapshots, *, outcome=None, check=False, existing=None):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            record = {
                "account": "111111111111",
                "region": "us-east-1",
                "environment": "dev",
                "source_sha": "b" * 40,
                "worker_image": IMAGE,
                "gateway_image": "gateway@sha256:" + "c" * 64,
                "phase": "ready",
                "retained": "unchanged",
                "human_tasks": {"selected": True, "phase": "prepared", "model_proof": existing or {}},
            }
            (directory / "worker-installation.json").write_text(json.dumps(record))
            with (
                patch.object(helper, "verify_target"),
                patch.object(helper, "read_snapshot", side_effect=snapshots),
                patch.object(helper, "kube", side_effect=[cronjob(), {"metadata": {"uid": "job-uid"}}]) as kube,
                patch.object(helper, "wait_job", return_value=outcome) as wait,
                patch.object(helper, "evaluate", wraps=lambda s, c: ORIGINAL_EVALUATE(s, c, NOW)),
            ):
                result = helper.run(directory, check)
            saved = json.loads((directory / "worker-installation.json").read_text())
            self.assertEqual(saved["retained"], "unchanged")
            self.assertEqual(saved["human_tasks"]["phase"], "prepared")
            return result, kube.call_count, wait.call_count, saved

    def test_already_proven_or_check_only_never_creates_a_job(self):
        for value, check in [(snapshot(True), False), (snapshot(), True)]:
            result, creates, waits, _ = self.run_case([value], check=check)
            self.assertEqual((creates, waits), (0, 0))
            self.assertEqual(result["status"], "ready" if value["evidence"] else "incomplete")

    def test_default_proof_suffices_despite_unused_stale_preference_and_region(self):
        value = snapshot(True)
        # Diagnostic selections/destinations never expand installer requirements.
        value["selected_models"].append("retired-unused-model")
        value["destinations"].append(dict(value["destinations"][0], region="us-west-2"))
        value["probe_config"].update(reason="zero_budget", enabled=False)
        result, calls, waits, saved = self.run_case([value])
        self.assertEqual(result["status"], "ready")
        self.assertEqual((calls, waits), (0, 0))
        self.assertEqual(saved["human_tasks"]["model_proof"]["required_keys"], value["required_keys"])

    def test_no_candidates_is_success_only_if_authoritative_all_key_proof_is_fresh(self):
        outcome = {"terminal": ["Complete"], "result": {"claimed": False, "reason": "no_candidates"}}
        for after, ready in [(snapshot(True), True), (snapshot(), False)]:
            result, calls, waits, _ = self.run_case([snapshot(), after], outcome=outcome)
            self.assertEqual((calls, waits), (2, 1))
            self.assertEqual(result["status"], "ready" if ready else "incomplete")
            if not ready:
                self.assertEqual(result["reason"], "supervisor_model_probe_no_candidates")

    def test_known_budget_refusal_creates_nothing(self):
        value = snapshot()
        value["probe_config"]["reason"] = "zero_budget"
        result, calls, waits, _ = self.run_case([value])
        self.assertEqual((calls, waits), (0, 0))
        self.assertEqual(result["reason"], "supervisor_model_probe_zero_budget")

    def test_resume_waits_original_uid_without_new_create_despite_current_budget_exhaustion(self):
        initial = snapshot()
        initial["probe_config"]["reason"] = "zero_slots"
        old = {"attempts": [{"name": "existing-job", "uid": "existing-uid", "deadline_seconds": 900}]}
        outcome = {"terminal": ["Complete"], "result": {"claimed": True, "outcome": "proven"}}
        result, calls, waits, _ = self.run_case([initial, snapshot(True)], existing=old, outcome=outcome)
        self.assertEqual((calls, waits), (0, 1))
        self.assertEqual(result["status"], "ready")


ORIGINAL_EVALUATE = helper.evaluate

if __name__ == "__main__":
    unittest.main()
