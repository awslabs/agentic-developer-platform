"""Controlled native/provider transports for the closure requirements snapshot."""

import base64
import copy
import hashlib
import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


SOURCE = Path(__file__).resolve().parents[2] / "poc" / "devlake"
ROOT = SOURCE.parents[3]


class ClosureNativeFixture:
    def __init__(self, manifest=None, selected=None):
        self.selected = selected or {"source_revision": "a" * 40, "definition_revision": "b" * 40,
                                     "dispatch_revision": "c" * 40, "run_id": "300", "run_attempt": "1"}
        self.manifest = manifest if manifest is not None else {
            **self.selected, "component_digests": {name: "1" * 64 for name in
                                                  ("gateway", "connector", "collector", "schema", "mapper", "configuration")},
            "pilot": {"run_id": "123", "run_attempt": "1", "dispatch_revision": "d" * 40}}
        self.mapping_path = "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
        self.mapping_raw = (ROOT / self.mapping_path).read_bytes()
        mapping = json.loads(self.mapping_raw)
        self.issues = {str(row["issue"]): {"number": row["issue"], "state": "open",
                       "body": f"Private controlled requirements for {row['issue']}",
                       "repository_url": "https://api.github.com/repos/aws-e/adp"} for row in mapping["criteria"]}
        self.requirements = [{"issue_number": issue["number"],
                              "body_sha256": hashlib.sha256(issue["body"].encode()).hexdigest()}
                             for issue in self.issues.values()]
        self.manifest.update(requirements=self.requirements, acceptance_mapping_sha256=hashlib.sha256(self.mapping_raw).hexdigest())
        self.correlation = "orch:00000000-0000-4000-8000-000000000001"
        self.flow_id = "00000000-0000-4000-8000-000000000002"
        self.config = {**{key: self.selected[key] for key in ("source_revision", "definition_revision", "dispatch_revision")},
                       "requirements": self.requirements, "correlation": self.correlation,
                       "acceptance_mapping_sha256": self.manifest["acceptance_mapping_sha256"],
                       "gateway": {"url": "https://gateway.example.invalid", "authorization": "Bearer private-reader",
                                   "allowed_hosts": ["gateway.example.invalid"], "flow_id": self.flow_id,
                                   "plan_version": 6, "plan_hash": "e" * 64, "decision_id": "private-accepted-decision"}}
        self.plans = [{"version": 6, "plan_hash": "e" * 64, "accepted_by_decision_id": "private-accepted-decision",
                       "superseded_at": None, "plan_document": {
                           "intent_ref": "8887", "acceptance_mapping": {
                               "source_revision": self.selected["source_revision"],
                               "mapping_sha256": self.manifest["acceptance_mapping_sha256"]},
                           "nodes": [{"issue_ref": str(item["issue_number"]), "repository_identity": "aws-e/adp",
                                      "requirement_revision": item["body_sha256"]} for item in self.requirements]}}]
        self.rows = [{"id": "native-dispatch-execution", "action_overflow": False, "actions": [{
            "id": "native-dispatch-action", "kind": "delivery_workflow_dispatch", "status": "succeeded",
            "attempt": 1, "resolved": True,
            "operation_key": "delivery-dispatch:" + self.selected["source_revision"] + ":initial",
            "dispatch_correlation_sha256": hashlib.sha256(self.correlation.encode()).hexdigest(),
            "receipt_ref": "github/actions/runs/" + self.selected["run_id"]}]}]
        self.pilot_run = {"id": int(self.manifest["pilot"]["run_id"]),
                          "run_attempt": int(self.manifest["pilot"]["run_attempt"]),
                          "head_sha": self.manifest["pilot"]["dispatch_revision"],
                          "event": "workflow_dispatch", "status": "completed", "conclusion": "success",
                          "path": ".github/workflows/devlake-poc-qualify.yml", "created_at": "2026-10-30T00:00:00Z"}
        self.moment = datetime(2026, 11, 1, tzinfo=timezone.utc)
        self.decisions = []
        self.attempts = {}
        self.pilot_attempts = {}
        self.native_calls = []
        self.provider_calls = []

    def clock(self):
        return self.moment

    def retain_dispatch_history(self, attempt):
        initial = self.rows[0]["actions"][0]
        self.selected["run_attempt"] = str(attempt)
        self.manifest["run_attempt"] = str(attempt)
        self.rows[0]["actions"] = [initial] + [
            {**initial, "id": f"native-rerun-action-{previous}",
             "operation_key": f"delivery-dispatch:{self.selected['source_revision']}:rerun:"
                              f"{self.selected['run_id']}:{previous}"}
            for previous in range(1, attempt)]
        self.attempts = {previous: {
            "id": int(self.selected["run_id"]), "run_attempt": previous,
            "head_sha": self.selected["dispatch_revision"], "event": "workflow_dispatch",
            "path": ".github/workflows/insights-poc-finalize.yml", "status": "completed", "conclusion": "success",
            "repository": {"full_name": "aws-e/adp"}, "head_repository": {"full_name": "aws-e/adp"},
            "display_title": "ADP deployment " + self.correlation,
            "created_at": "2026-10-31T00:00:00Z", "updated_at": "2026-10-31T01:00:00Z",
        } for previous in range(1, attempt)}

    def read(self, url, authorization, allowed_hosts):
        if authorization != "Bearer private-reader" or allowed_hosts != ["gateway.example.invalid"]:
            raise AssertionError("unexpected native credentials or endpoint")
        self.native_calls.append(url)
        base = "https://gateway.example.invalid/api/orchestration/flows/" + self.flow_id
        if url == base + "/plans":
            document = self.plans
        elif url.startswith(base + "/execution?"):
            offset = int(parse_qs(urlsplit(url).query)["offset"][0])
            document = {"flow_id": self.flow_id, "legacy": False, "total": len(self.rows), "offset": offset,
                        "executions": self.rows[offset:offset + 200]}
        elif url.startswith(base + "/human-decisions?"):
            query = parse_qs(urlsplit(url).query)
            document = {"scope": "human-decision-ledger-v1", "flow_id": self.flow_id, "complete": True,
                        "started_at": query["started_at"][0], "ended_at": query["ended_at"][0], "decisions": self.decisions}
        else:
            raise AssertionError("unexpected native route: " + url)
        raw = json.dumps(document, sort_keys=True).encode()
        return json.loads(raw), hashlib.sha256(raw).hexdigest()

    def retain_pilot_history(self, attempt):
        pilot = self.manifest["pilot"]
        pilot.setdefault("source_revision", "f" * 40)
        pilot["run_attempt"] = str(attempt)
        correlation = "orch:00000000-0000-4000-8000-000000000004"
        self.pilot_run.update(run_attempt=attempt, display_title="ADP deployment " + correlation,
                              repository={"full_name": "aws-e/adp"}, head_repository={"full_name": "aws-e/adp"},
                              updated_at="2026-10-31T00:00:00Z")
        self.pilot_attempts = {number: {**self.pilot_run, "run_attempt": number}
                               for number in range(1, attempt + 1)}
        self.rows.append({"id": "native-pilot-execution", "action_overflow": False, "actions": [
            {"id": f"native-pilot-action-{number}", "kind": "delivery_workflow_dispatch", "status": "succeeded",
             "attempt": 1, "resolved": True, "receipt_ref": "github/actions/runs/" + pilot["run_id"],
             "operation_key": "delivery-dispatch:" + pilot["source_revision"] + ":" + (
                 "initial" if number == 1 else f"rerun:{pilot['run_id']}:{number - 1}"),
             "dispatch_correlation_sha256": hashlib.sha256(correlation.encode()).hexdigest()}
            for number in range(1, attempt + 1)]})

    def request(self, path):
        self.provider_calls.append(path)
        prefix = "repos/aws-e/adp/"
        attempts = prefix + "actions/runs/" + self.selected["run_id"] + "/attempts/"
        if path.startswith(attempts):
            return json.dumps(self.attempts[int(path.removeprefix(attempts))]).encode()
        pilot_attempts = prefix + "actions/runs/" + self.manifest["pilot"]["run_id"] + "/attempts/"
        if path.startswith(pilot_attempts):
            return json.dumps(self.pilot_attempts[int(path.removeprefix(pilot_attempts))]).encode()
        if path == prefix + "actions/runs/" + self.manifest["pilot"]["run_id"]:
            return json.dumps(self.pilot_run).encode()
        if path.startswith(prefix + "issues/"):
            return json.dumps(self.issues[path.removeprefix(prefix + "issues/")]).encode()
        if path.startswith(prefix + "contents/"):
            source_path, revision = path.removeprefix(prefix + "contents/").split("?ref=")
            if revision != self.selected["source_revision"]:
                raise AssertionError("unexpected source revision")
            content = self.mapping_raw if source_path == self.mapping_path else (ROOT / source_path).read_bytes()
            return json.dumps({"type": "file", "path": source_path, "encoding": "base64",
                               "content": base64.b64encode(content).decode(), "size": len(content),
                               "sha": hashlib.sha1(f"blob {len(content)}\0".encode() + content).hexdigest()}).encode()
        raise AssertionError("unexpected provider route: " + path)


class ClosureNativeSourceTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import closure_native_source

        self.source = closure_native_source
        self.fixture = ClosureNativeFixture()

    def collect(self, **overrides):
        fixture = self.fixture
        return self.source.collect(fixture.manifest, fixture.selected, fixture.config,
                                   **{"read": fixture.read, "request": fixture.request, "clock": fixture.clock, **overrides})

    def test_real_sources_bind_requirements_and_measure_decisions_without_final_verdict(self):
        result = self.collect()
        self.assertEqual(result["scope"], "independent-closure-native-snapshot")
        self.assertEqual(result["requirements"]["issue_count"], 14)
        self.assertEqual(result["acceptance_mapping"]["criterion_count"], 49)
        self.assertEqual(result["human_decisions"]["decision_count"], 0)
        self.assertEqual(result["window_started_at"], "2026-10-30T00:00:00+00:00")
        self.assertEqual(result["observed_at"], self.fixture.moment.isoformat())
        self.assertNotIn("private-reader", json.dumps(result))
        self.assertNotIn("Private controlled requirements", json.dumps(result))
        self.assertNotIn("private-accepted-decision", json.dumps(result))
        for field in ("status", "decision_authority", "cleanup_status", "unresolved_operations"):
            self.assertNotIn(field, result)
        self.assertFalse(any("recovery" in url or "verdict" in url for url in self.fixture.native_calls))

    def test_human_intervention_remains_visible(self):
        self.fixture.decisions = [{"id": "00000000-0000-4000-8000-000000000003", "node_id": None,
                                   "kind": "human_instruction", "created_at": "2026-10-31T00:00:00+00:00"}]
        self.assertEqual(self.collect()["human_decisions"]["decision_count"], 1)

    def authority(self):
        return {**{key: self.fixture.selected[key] for key in
                   ("source_revision", "definition_revision", "dispatch_revision", "run_id", "run_attempt")},
                "scope": "independent-authority-readback", "workflow": "insights-poc-finalize.yml",
                "artifact_id": "901", "receipt_sha256": "a" * 64}

    def test_native_predicates_do_not_wait_for_their_own_dispatch_verdict(self):
        self.fixture.rows[0]["actions"][0].update(status="unknown", resolved=False, receipt_ref=None)
        snapshot = self.collect()
        result = self.source.evaluate(self.fixture.manifest, snapshot, self.authority())
        self.assertEqual(result["status"], "pass")
        self.assertEqual(set(result["predicates"].values()), {"pass"})
        self.assertEqual(snapshot["operations"]["unresolved_count"], 0)
        self.assertEqual(snapshot["operations"]["observed_action_count"], 1)
        self.assertEqual(snapshot["operations"]["current_dispatch_sha256"], snapshot["dispatch_action_sha256"])
        self.assertFalse(any("verdict" in url for url in self.fixture.native_calls))
        self.assertNotIn("native-dispatch-action", json.dumps(snapshot))

    def test_other_unresolved_actions_and_unverified_successes_remain_incomplete(self):
        for status in ("prepared", "dispatched", "unknown", "succeeded"):
            other = {"id": "private-other-action", "operation_key": "private-other-operation", "kind": "provider_write",
                     "attempt": 1, "status": status, "resolved": status == "succeeded", "receipt_ref": "private-receipt"}
            self.fixture.rows[0]["actions"] = self.fixture.rows[0]["actions"][:1] + [other]
            with self.subTest(status=status):
                snapshot = self.collect()
                operations = snapshot["operations"]
                self.assertEqual(operations["observed_action_count"], 2)
                self.assertEqual(operations["unresolved_count"], int(status != "succeeded"))
                self.assertEqual(operations["unverified_success_count"], int(status == "succeeded"))
                result = self.source.evaluate(self.fixture.manifest, snapshot, self.authority())
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["predicates"]["operation_readback"], "incomplete")
                self.assertNotIn("private-other", json.dumps(snapshot))
                self.assertNotIn("private-receipt", json.dumps(snapshot))

    def test_settled_closure_attempts_are_verified_without_waiting_for_current_verdict(self):
        self.fixture.retain_dispatch_history(3)
        snapshot = self.collect()
        operations = snapshot["operations"]
        self.assertEqual(self.source.evaluate(self.fixture.manifest, snapshot, self.authority())["status"], "pass")
        self.assertEqual(operations["verified_dispatch_count"], 2)
        self.assertEqual(operations["unverified_success_count"], 0)
        self.assertEqual(sum("/attempts/" in path for path in self.fixture.provider_calls), 4)
        self.assertFalse(any(path.endswith("/attempts/3") for path in self.fixture.provider_calls))
        self.assertNotIn(self.fixture.correlation, json.dumps(snapshot))

    def test_terminal_provider_failure_settles_dispatch_without_claiming_workflow_success(self):
        self.fixture.retain_dispatch_history(2)
        self.fixture.rows[0]["actions"][0]["receipt_ref"] = None
        for conclusion in ("failure", "cancelled", "timed_out", "skipped", "neutral", "action_required"):
            self.fixture.attempts[1]["conclusion"] = conclusion
            with self.subTest(conclusion=conclusion):
                snapshot = self.collect()
                self.assertEqual(snapshot["operations"]["verified_dispatch_count"], 1)
                self.assertEqual(snapshot["operations"]["failed_workflow_count"], 1)
                result = self.source.evaluate(self.fixture.manifest, snapshot, self.authority())
                self.assertEqual(result["status"], "pass")
                self.assertEqual(result["predicates"]["operation_readback"], "pass")

    def test_pinned_pilot_dispatches_are_verified_separately_from_closure_attempts(self):
        self.fixture.retain_dispatch_history(3)
        self.fixture.retain_pilot_history(2)
        self.fixture.pilot_attempts[1]["conclusion"] = "failure"
        self.fixture.rows[-1]["actions"][0]["receipt_ref"] = None
        snapshot = self.collect()
        operations = snapshot["operations"]
        self.assertEqual(operations["verified_dispatch_count"], 4)
        self.assertEqual(operations["failed_workflow_count"], 1)
        self.assertEqual(operations["unverified_success_count"], 0)
        self.assertEqual(self.source.evaluate(self.fixture.manifest, snapshot, self.authority())["status"], "pass")
        self.assertEqual(sum("/actions/runs/123/attempts/" in path for path in self.fixture.provider_calls), 4)
        self.assertFalse(any(path.endswith("/actions/runs/300/attempts/3") for path in self.fixture.provider_calls))
        self.assertNotIn("native-pilot-action", json.dumps(snapshot))

    def test_pilot_attempts_reject_foreign_changed_and_nonterminal_readbacks(self):
        self.fixture.retain_pilot_history(2)
        original = copy.deepcopy(self.fixture.pilot_attempts[2])
        for change in ({"id": 300}, {"run_attempt": 1}, {"run_attempt": True}, {"head_sha": "0" * 40},
                       {"event": "pull_request"}, {"path": ".github/workflows/insights-poc-finalize.yml"},
                       {"display_title": "ADP deployment foreign"}, {"repository": {"full_name": "foreign/adp"}},
                       {"head_repository": {"full_name": "foreign/adp"}}, {"conclusion": "failure"},
                       {"status": "in_progress", "conclusion": None}, {"updated_at": "2026-11-02T00:00:00Z"},
                       {"created_at": "2026-10-30T01:00:00Z"}):
            self.fixture.pilot_attempts[2] = {**original, **change}
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "pilot attempt"):
                self.collect()

    def test_unbound_and_pending_pilot_attempts_cannot_settle_operations(self):
        self.fixture.retain_pilot_history(2)
        actions = self.fixture.rows[-1]["actions"]
        original = copy.deepcopy(actions[0])
        for change in ({"dispatch_correlation_sha256": "0" * 64},
                       {"operation_key": "delivery-dispatch:" + "0" * 40 + ":initial"}):
            actions[0] = {**original, **change}
            with self.subTest(change=change):
                snapshot = self.collect()
                self.assertEqual(snapshot["operations"]["unverified_success_count"], 1)
                self.assertEqual(self.source.evaluate(self.fixture.manifest, snapshot, self.authority())["status"], "incomplete")
        actions[0] = original
        self.fixture.pilot_attempts[1].update(status="in_progress", conclusion=None)
        snapshot = self.collect()
        self.assertEqual(snapshot["operations"]["unverified_success_count"], 1)
        self.assertEqual(self.source.evaluate(self.fixture.manifest, snapshot, self.authority())["status"], "incomplete")

    def test_pilot_attempt_pins_receipts_and_provider_bytes_cannot_be_replaced(self):
        self.fixture.retain_pilot_history(1)
        action = self.fixture.rows[-1]["actions"][0]
        original = copy.deepcopy(action)
        for change in ({"receipt_ref": "github/actions/runs/999"},
                       {"operation_key": "delivery-dispatch:" + self.fixture.manifest["pilot"]["source_revision"] + ":rerun:999:1"}):
            action.update(change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "pilot attempt"):
                self.collect()
            action.update(original)
        seen = 0

        def request(path):
            nonlocal seen
            raw = self.fixture.request(path)
            if path.endswith("/123/attempts/1"):
                seen += 1
                if seen == 2:
                    return raw + b" "
            return raw

        with self.assertRaisesRegex(ValueError, "pilot attempt.*changed"):
            self.collect(request=request)
        self.fixture.rows[-1]["actions"].append({**original, "id": "replayed-pilot-action"})
        with self.assertRaisesRegex(ValueError, "pilot attempt.*reused"):
            self.collect()

    def test_pilot_acceptance_requires_native_source_and_correlation_pins(self):
        self.fixture.retain_pilot_history(1)
        original = copy.deepcopy(self.fixture.manifest["pilot"])
        for source in (None, "main"):
            self.fixture.manifest["pilot"]["source_revision"] = source
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "pilot attempt.*source"):
                self.collect()
        self.fixture.manifest["pilot"] = original
        self.fixture.pilot_run["display_title"] = None
        with self.assertRaisesRegex(ValueError, "pilot attempt.*correlation"):
            self.collect()

    def test_one_native_action_cannot_be_used_for_both_pilot_and_closure(self):
        self.fixture.retain_dispatch_history(2)
        pilot = self.fixture.manifest["pilot"]
        pilot["source_revision"] = self.fixture.selected["source_revision"]
        self.fixture.pilot_run["display_title"] = "ADP deployment " + self.fixture.correlation
        self.fixture.rows[0]["actions"][0]["receipt_ref"] = None
        with self.assertRaisesRegex(ValueError, "pilot attempt.*reused"):
            self.collect()

    def test_attempt_readback_rejects_foreign_replayed_or_changed_runs(self):
        self.fixture.retain_dispatch_history(3)
        original = copy.deepcopy(self.fixture.attempts[1])
        for change in ({"id": 999}, {"run_attempt": 2}, {"run_attempt": True},
                       {"head_sha": "0" * 40}, {"event": "pull_request"},
                       {"path": ".github/workflows/foreign.yml"}, {"display_title": "ADP deployment foreign"},
                       {"repository": {"full_name": "foreign/adp"}}, {"head_repository": {"full_name": "foreign/adp"}},
                       {"repository": None}, {"head_repository": []}, {"conclusion": "unknown"},
                       {"updated_at": "2026-11-02T00:00:00Z"}, {"created_at": "2026-11-02T00:00:00Z"},
                       {"status": "completed", "conclusion": None}):
            self.fixture.attempts[1] = {**original, **change}
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "closure attempt"):
                self.collect()

    def test_pending_attempt_is_not_success_and_unbound_operations_stay_unverified(self):
        self.fixture.retain_dispatch_history(3)
        self.fixture.attempts[1].update(status="in_progress", conclusion=None)
        snapshot = self.collect()
        self.assertEqual(snapshot["operations"]["unverified_success_count"], 1)
        self.assertEqual(self.source.evaluate(self.fixture.manifest, snapshot, self.authority())["status"], "incomplete")
        self.fixture.rows[0]["actions"][0]["dispatch_correlation_sha256"] = "0" * 64
        snapshot = self.collect()
        self.assertEqual(snapshot["operations"]["unverified_success_count"], 1)

    def test_attempt_readback_must_remain_stable_and_cannot_be_reused(self):
        self.fixture.retain_dispatch_history(3)
        seen = 0

        def request(path):
            nonlocal seen
            raw = self.fixture.request(path)
            if path.endswith("/attempts/1"):
                seen += 1
                if seen == 2:
                    return raw + b" "
            return raw

        with self.assertRaisesRegex(ValueError, "closure attempt.*changed"):
            self.collect(request=request)
        self.fixture.rows[0]["actions"].append({**self.fixture.rows[0]["actions"][0], "id": "replay"})
        with self.assertRaisesRegex(ValueError, "closure attempt.*reused"):
            self.collect()

    def test_provider_count_or_missing_readback_digest_cannot_earn_success(self):
        self.fixture.retain_dispatch_history(3)
        original = self.collect()
        for field, value in (("verified_dispatch_count", 3), ("failed_workflow_count", 3),
                             ("provider_runs_sha256", "not-a-digest")):
            snapshot = copy.deepcopy(original)
            snapshot["operations"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.source.evaluate(self.fixture.manifest, snapshot, self.authority())
        del original["operations"]["provider_runs_sha256"]
        with self.assertRaises(ValueError):
            self.source.evaluate(self.fixture.manifest, original, self.authority())

    def test_operation_state_cannot_claim_unknown_is_resolved(self):
        original = copy.deepcopy(self.fixture.rows[0]["actions"][0])
        for change in ({"status": "unknown", "resolved": True}, {"attempt": True},
                       {"operation_key": ""}, {"status": "missing"}, {"receipt_ref": {}}, {"kind": None}):
            other = {**original, "id": "other", "operation_key": "other-operation", **change}
            self.fixture.rows[0]["actions"] = [original, other]
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "operation state"):
                self.collect()

    def test_native_predicates_require_current_authority_and_operation_inventory(self):
        snapshot = self.collect()
        result = self.source.evaluate(self.fixture.manifest, snapshot)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["predicates"]["current_job_authority"], "incomplete")
        del snapshot["operations"]
        result = self.source.evaluate(self.fixture.manifest, snapshot, self.authority())
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["predicates"]["operation_readback"], "incomplete")

    def test_native_evaluation_rejects_foreign_authority_and_altered_bindings(self):
        original = self.collect()
        for field, value in (("run_id", "999"), ("dispatch_revision", "0" * 40),
                             ("workflow", "foreign.yml"), ("receipt_sha256", "invalid")):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "current job authority"):
                self.source.evaluate(self.fixture.manifest, original, {**self.authority(), field: value})
        for change in ({"accepted_requirements_sha256": "0" * 64}, {"run_attempt": "2"},
                       {"acceptance_mapping": {**original["acceptance_mapping"], "plan_binding_sha256": "0" * 64}},
                       {"operations": {**original["operations"], "unresolved_count": 1}},
                       {"operations": {**original["operations"], "current_dispatch_sha256": "0" * 64}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.source.evaluate(self.fixture.manifest, {**original, **change}, self.authority())

    def test_measured_human_intervention_is_failed_not_missing(self):
        self.fixture.decisions = [{"id": "00000000-0000-4000-8000-000000000003", "node_id": None,
                                   "kind": "human_instruction", "created_at": "2026-10-31T00:00:00+00:00"}]
        self.fixture.retain_dispatch_history(3)
        result = self.source.evaluate(self.fixture.manifest, self.collect(), self.authority())
        self.assertEqual(result["predicates"]["operation_readback"], "pass")
        self.assertEqual(result["predicates"]["human_interventions"], "fail")
        self.assertEqual(result["status"], "fail")

    def test_refuses_stale_foreign_and_ambiguous_plan(self):
        original = copy.deepcopy(self.fixture.plans)
        for change in ({"superseded_at": "2026-10-31T00:00:00Z"}, {"version": 7},
                       {"plan_hash": "f" * 64}, {"accepted_by_decision_id": "foreign"}):
            self.fixture.plans = [{**original[0], **change}]
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.collect()
        self.fixture.plans = original * 2
        with self.assertRaisesRegex(ValueError, "missing, superseded or changed"):
            self.collect()

    def test_requirement_changes_and_code_sha_substitution_are_refused(self):
        first = next(iter(self.fixture.issues))
        self.fixture.issues[first]["body"] += " changed"
        with self.assertRaisesRegex(ValueError, "requirement revision changed"):
            self.collect()
        self.fixture = ClosureNativeFixture()
        self.fixture.plans[0]["plan_document"]["nodes"][0]["requirement_revision"] = self.fixture.selected["source_revision"]
        with self.assertRaisesRegex(ValueError, "requirement revision"):
            self.collect()

    def test_dispatch_must_belong_to_the_current_authorized_operation(self):
        original = copy.deepcopy(self.fixture.rows)
        for change in ({"dispatch_correlation_sha256": "f" * 64}, {"kind": "unrelated"},
                       {"operation_key": "delivery-dispatch:" + "f" * 40 + ":initial"},
                       {"receipt_ref": "github/actions/runs/999"}, {"status": "failed"}):
            self.fixture.rows = copy.deepcopy(original)
            self.fixture.rows[0]["actions"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.collect()
        self.fixture.rows = copy.deepcopy(original)
        self.fixture.rows[0]["action_overflow"] = True
        with self.assertRaisesRegex(ValueError, "truncated"):
            self.collect()

    def test_pilot_identity_and_creation_time_cannot_shorten_decision_window(self):
        original = copy.deepcopy(self.fixture.pilot_run)
        for change in ({"run_attempt": 2}, {"head_sha": "f" * 40}, {"id": 999},
                       {"status": "in_progress"}, {"conclusion": "failure"},
                       {"created_at": "2026-11-02T00:00:00Z"}, {"path": ".github/workflows/other.yml"}):
            self.fixture.pilot_run = {**original, **change}
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.collect()

    def test_plan_or_dispatch_change_during_readback_is_refused(self):
        for endpoint in ("/plans", "/execution?"):
            seen = 0

            def read(url, authorization, allowed_hosts):
                nonlocal seen
                document, digest = self.fixture.read(url, authorization, allowed_hosts)
                if endpoint in url:
                    seen += 1
                    if seen == 2:
                        digest = "0" * 64
                return document, digest

            with self.subTest(endpoint=endpoint), self.assertRaisesRegex(ValueError, "changed during readback"):
                self.collect(read=read)

    def test_bound_pagination_includes_the_current_dispatch(self):
        self.fixture.retain_dispatch_history(3)
        history = self.fixture.rows[0]
        current = {"id": "current-execution", "action_overflow": False, "actions": [history["actions"].pop()]}
        self.fixture.rows = [history] + [{"id": f"execution-{index}", "action_overflow": False, "actions": []}
                                        for index in range(199)] + [current]
        self.assertEqual(self.collect()["dispatch_action_sha256"],
                         hashlib.sha256(b"native-rerun-action-2").hexdigest())
        self.assertEqual(sum("offset=200" in url for url in self.fixture.native_calls), 2)

    def test_rerun_dispatch_requires_the_immediately_previous_attempt(self):
        self.fixture.retain_dispatch_history(3)
        action = self.fixture.rows[0]["actions"][-1]
        prefix = "delivery-dispatch:" + self.fixture.selected["source_revision"] + ":rerun:"
        self.assertEqual(self.collect()["run_attempt"], "3")
        for suffix in ("300:1", "300:3", "301:2"):
            action["operation_key"] = prefix + suffix
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "missing or ambiguous"):
                self.collect()

    def test_reruns_select_current_dispatch_without_discarding_history(self):
        for attempt in (2, 3, 4):
            self.fixture = ClosureNativeFixture()
            self.fixture.retain_dispatch_history(attempt)
            before = copy.deepcopy(self.fixture.rows)
            with self.subTest(attempt=attempt):
                result = self.collect()
                self.assertEqual(result["run_attempt"], str(attempt))
                self.assertEqual(result["dispatch_action_sha256"], hashlib.sha256(
                    f"native-rerun-action-{attempt - 1}".encode()).hexdigest())
                self.assertEqual(self.fixture.rows, before)

    def test_duplicate_current_dispatch_remains_ambiguous_across_pages(self):
        self.fixture.retain_dispatch_history(3)
        duplicate = {**self.fixture.rows[0]["actions"][-1], "id": "duplicate-current-dispatch"}
        self.fixture.rows += [{"id": f"execution-{index}", "action_overflow": False, "actions": []}
                              for index in range(199)]
        self.fixture.rows.append({"id": "duplicate-execution", "action_overflow": False, "actions": [duplicate]})
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            self.collect()

    def test_historical_dispatches_cannot_replace_a_missing_or_foreign_current_action(self):
        self.fixture.retain_dispatch_history(3)
        actions = self.fixture.rows[0]["actions"]
        current = actions.pop()
        with self.assertRaisesRegex(ValueError, "missing or ambiguous"):
            self.collect()
        for change in ({"dispatch_correlation_sha256": "f" * 64},
                       {"operation_key": "delivery-dispatch:" + "f" * 40 + ":rerun:300:2"},
                       {"kind": "unrelated"}, {"status": "failed"},
                       {"receipt_ref": "github/actions/runs/999"}):
            actions.append({**current, **change})
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.collect()
            actions.pop()

    def test_incomplete_human_ledger_never_becomes_zero_decisions(self):
        def read(url, authorization, allowed_hosts):
            document, digest = self.fixture.read(url, authorization, allowed_hosts)
            if "/human-decisions?" in url:
                document["complete"] = False
            return document, digest

        with self.assertRaisesRegex(ValueError, "foreign or truncated"):
            self.collect(read=read)

    def test_long_or_nonpositive_decision_windows_are_refused(self):
        for started in ("2026-10-20T00:00:00Z", "2026-11-01T00:00:00Z"):
            self.fixture.pilot_run["created_at"] = started
            with self.subTest(started=started), self.assertRaisesRegex(ValueError, "window is incomplete"):
                self.collect()


if __name__ == "__main__":
    unittest.main()
