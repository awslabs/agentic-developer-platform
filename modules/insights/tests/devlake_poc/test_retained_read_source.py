"""Retained-access source through the cleanup CLI and the actual Insights result reader."""

import copy
import hashlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit

from modules.insights.tests.devlake_poc.test_campaign_cleanup import CampaignFixture
from modules.insights.tests.devlake_poc.test_workload_source import IntentStore
from modules.insights.tests import test_results_read as results_tests

import infrastructure_source
import operating_batch_source
import retained_read_source as source
import shared_state_source


class Response(io.BytesIO):
    def __init__(self, status, raw):
        super().__init__(raw)
        self.status = status


class RetainedReadTests(CampaignFixture):
    def setUp(self):
        super().setUp()
        reference = results_tests.reference("work", "example-work")
        self.frozen = {"updates": [{"update_id": "update-one", "revision": reference["record_revision"],
                                     "source_at": results_tests.TIME, "result_ref": reference}]}
        self.launch["frozen_sha256"] = self.cleanup.campaign._digest(self.frozen)
        self.record["campaign"]["launch_sha256"] = hashlib.sha256(json.dumps(self.launch).encode()).hexdigest()
        _, client = self.store()
        self.private = IntentStore()
        self.private.objects[(self.campaign_id, self.source_revision, "initial")] = client.snapshot
        self.private.parent = hashlib.sha256(client.snapshot).hexdigest()
        params = {"view": "business_context", "product_id": "example-product", "as_of": results_tests.TIME, "limit": "100"}
        self.selected = {"served": {"source_revision": self.source_revision, "bindings": {"update-one": reference},
                                   "gateway": {"tenant_id": "example-tenant", "project_id": "example-project",
                                               "product_id": "example-product", "dataset_version": "example-dataset-1",
                                               "as_of": results_tests.TIME, "allowed_hosts": ["gateway.example.test"],
                                               "url": "https://gateway.example.test/engineering-insights/v1/projects/example-project/results?" + urlencode(params)}},
                         "control": {"user_id": "control-user", "authorization": "Bearer control-fixture-secret"},
                         "probe": {"user_id": "probe-user", "authorization": "Bearer probe-fixture-secret"}}
        self.sources = {"campaign_id": self.campaign_id, "source_revision": self.source_revision,
                        "windows": {f"window-{index:02}": {key: {"source_revision": self.source_revision}
                                                          for key in ("collection", "profile")} for index in range(12)},
                        source.KEY: self.selected}
        operating_batch_source.publish_inventory(self.sources, self.private, self.campaign_id, self.source_revision)
        self.identities = {self.selected[name]["authorization"]: ("example-tenant", self.selected[name]["user_id"])
                           for name in ("control", "probe")}
        self.profile_allowed = {"control-user": True, "probe-user": True}
        self.results_allowed = dict(self.profile_allowed)
        self.native_profile = {"tenant_id": "example-tenant", "project_id": "example-project",
                               "product_id": "example-product", "revision": 1,
                               "configuration": {"basic": {"name": "Retained product"}}, "provenance": []}
        self.snapshot = results_tests.fixture()
        self.policy = results_tests.shared_policy(self.snapshot)
        reader = results_tests.results.ResultsReader(
            lambda tenant, project: self.snapshot,
            lambda tenant, project, viewer: self.results_allowed.get(viewer, False),
            "fixture-cursor-secret", read_policy=lambda tenant, project: self.policy,
            can_read_policy=lambda tenant, project, viewer, policy: self.results_allowed.get(viewer, False))
        self.app = results_tests.results.ResultsApp(reader, lambda environ: self.identities.get(environ["HTTP_AUTHORIZATION"]))
        self.requests = []
        self.responses = {}
        self.binding_entries = []
        transport = mock.patch.object(source, "build_opener", return_value=self)
        transport.start()
        self.addCleanup(transport.stop)

    def open(self, request, timeout):
        self.assertEqual(timeout, 30)
        parsed = urlsplit(request.full_url)
        token = request.get_header("Authorization")
        self.assertEqual((parsed.scheme, parsed.hostname), ("https", "gateway.example.test"))
        self.requests.append((parsed.path, token))
        identity = self.identities.get(token)
        if parsed.path in self.responses:
            status, document = self.responses[parsed.path]
        elif identity is None:
            status, document = 401, {"detail": "invalid token"}
        elif parsed.path == "/auth/me":
            status, document = 200, {"org_id": identity[0], "user_id": identity[1]}
        elif parsed.path == "/v1/products/example-product/projects/example-project":
            status, document = (200, self.native_profile) if self.profile_allowed.get(identity[1]) else (
                404, {"detail": {"code": "not_found"}})
        elif parsed.path == "/v1/products/example-product/projects/example-project/bindings":
            self.assertEqual(identity[1], "control-user")
            cursor = parse_qs(parsed.query).get("cursor", [""])[0]
            rows = sorted((entry for entry in self.binding_entries if entry["id"] > cursor), key=lambda entry: entry["id"])
            page = rows[:50]
            status, document = 200, {"items": page, "next_cursor": page[-1]["id"] if len(rows) > 50 else None}
        elif parsed.path == "/engineering-insights/v1/projects/example-project/results":
            statuses = []
            raw = b"".join(self.app({"PATH_INFO": parsed.path, "QUERY_STRING": parsed.query,
                                    "REQUEST_METHOD": "GET", "HTTP_AUTHORIZATION": token},
                                   lambda status, headers: statuses.append(status)))
            status, document = int(statuses[0].split()[0]), json.loads(raw)
        else:
            raise AssertionError(parsed.path)
        raw = json.dumps(document).encode()
        if status != 200:
            raise HTTPError(request.full_url, status, "fixture response", {}, io.BytesIO(raw))
        return Response(status, raw)

    def source_path(self):
        path = Path(self.temporary.name) / "sources.json"
        path.write_text(json.dumps(self.sources))
        path.chmod(0o600)
        return path

    def run_cleanup(self, mode="scheduled", action="probe"):
        event = "schedule" if mode == "scheduled" else "workflow_dispatch"
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": event,
                                         "FEATURE_DEVLAKE_CONNECTORS_ENABLED": "false",
                                         "ADP_DEVLAKE_CAMPAIGN_ID": self.campaign_id,
                                         "ADP_DEVLAKE_CAMPAIGN_REVISION": self.source_revision}), \
                mock.patch.object(self.checkpoint_store, "Store", return_value=self.private), \
                mock.patch.object(sys, "argv", ["campaign_cleanup.py", "--config", str(self.config),
                    "--source-config", str(self.source_path()), "--campaign-id", self.campaign_id,
                    "--revision", self.source_revision, "--mode", mode, "--action", action]):
            self.cleanup.main()

    def observed(self):
        with mock.patch.object(infrastructure_source.finalize, "revision", return_value=self.revision), \
                mock.patch.object(infrastructure_source.finalize, "aws", self.aws), \
                mock.patch.object(self.checkpoint_store, "Store", return_value=self.private):
            return infrastructure_source.collect({"source_revision": self.revision, "optional_cleanup": {
                "campaign_sources": str(self.source_path()), "campaign_store": str(self.config)}},
                self.revision, "finalized")["observations"]["cleanup"]

    def revoke(self):
        self.profile_allowed["probe-user"] = False
        self.results_allowed["probe-user"] = False

    def select_binding_preservation(self, count=1):
        self.selected["preserve_bindings"] = True
        self.binding_entries = [{"id": f"binding-{index:03}", "project_id": "example-project",
                                 "generation": 1, "revision": 2, "status": "healthy",
                                 "selection": {"kind": "repository", "provider": "github", "namespace": "example-org",
                                               "native_id": f"repository-{index}",
                                               "connection_ref": {"kind": "github_installation", "id": "shared-installation"}}}
                                for index in range(count)]
        del self.private.objects[(self.campaign_id, self.source_revision, "source-inventory")]
        operating_batch_source.publish_inventory(self.sources, self.private, self.campaign_id, self.source_revision)

    def test_shared_binding_choices_and_access_survive_cleanup_and_private_restart(self):
        self.select_binding_preservation(51)
        self.private.lost_ack = True
        self.run_cleanup()
        baseline = self.record[source.FIELD]
        self.revoke()
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.private.objects), self.private.parent
        self.private = fresh
        self.requests.clear()
        self.run_cleanup()
        self.assertEqual(self.requests, [])
        self.assertEqual(self.record[source.FIELD], baseline)
        observed = self.observed()
        self.assertEqual(observed[source.KEY]["status"], "verified")
        self.assertEqual(shared_state_source.cleanup_outcome(observed), "not-run")
        stored = str(self.private.objects)
        for private in ("shared-installation", "binding-000", "example-org", "control-fixture-secret"):
            self.assertNotIn(private, stored)

    def test_removed_restricted_or_unlinked_binding_is_a_cleanup_failure(self):
        self.select_binding_preservation()
        self.run_cleanup()
        self.revoke()
        original = copy.deepcopy(self.binding_entries)
        for status in ("deleted", "restricted", "unlinked"):
            self.binding_entries = copy.deepcopy(original)
            if status == "deleted":
                self.binding_entries.clear()
            else:
                self.binding_entries[0]["status"] = status
                self.binding_entries[0].pop("selection")
            with self.subTest(status=status):
                observed = self.observed()
                self.assertEqual(observed[source.KEY]["status"], "changed")
                self.assertEqual(shared_state_source.cleanup_outcome(observed), "fail")

    def test_changed_generation_revision_or_connection_cannot_preserve_binding(self):
        self.select_binding_preservation()
        self.run_cleanup()
        self.revoke()
        original = copy.deepcopy(self.binding_entries)
        for mutate in (lambda entry: entry.update(generation=2), lambda entry: entry.update(revision=3),
                       lambda entry: entry["selection"]["connection_ref"].update(id="replacement-installation"),
                       lambda entry: entry["selection"].update(native_id="replacement-repository")):
            self.binding_entries = copy.deepcopy(original)
            mutate(self.binding_entries[0])
            self.assertEqual(self.observed()[source.KEY]["status"], "changed")

    def test_binding_health_expiry_does_not_imply_selection_or_access_was_removed(self):
        self.select_binding_preservation()
        self.run_cleanup()
        self.revoke()
        self.binding_entries[0].update(status="degraded", observed_at="2026-10-01T00:00:00Z",
                                       stale_after="2026-10-02T00:00:00Z")
        self.assertEqual(self.observed()[source.KEY]["status"], "verified")

    def test_known_binding_loss_is_not_hidden_by_unavailable_retained_result(self):
        self.select_binding_preservation()
        self.run_cleanup()
        self.revoke()
        self.binding_entries.clear()
        self.responses["/engineering-insights/v1/projects/example-project/results"] = (503, {"error": "outage"})
        self.assertEqual(self.observed()[source.KEY]["status"], "changed")

    def test_missing_binding_baseline_cannot_be_added_after_cleanup(self):
        self.select_binding_preservation()
        self.binding_entries.clear()
        self.run_cleanup()
        self.assertIn("finalization_complete", self.record)
        self.revoke()
        self.assertEqual(self.observed()[source.KEY]["status"], "unavailable")

    def test_incomplete_foreign_or_malformed_binding_pages_remain_unknown(self):
        self.select_binding_preservation()
        self.run_cleanup()
        self.revoke()
        original = copy.deepcopy(self.binding_entries[0])
        path = "/v1/products/example-product/projects/example-project/bindings"
        pages = [({}, 200), ({"items": [], "next_cursor": "missing-page"}, 200),
                 ({"items": [original, original], "next_cursor": None}, 200),
                 ({"items": [{**original, "project_id": "foreign"}], "next_cursor": None}, 200),
                 ({"items": [{**original, "revision": True}], "next_cursor": None}, 200),
                 ({"items": [{**original, "status": "revoked"}], "next_cursor": None}, 200),
                 ({"error": "unavailable"}, 503)]
        for document, status in pages:
            self.responses[path] = status, document
            with self.subTest(document=document):
                self.assertEqual(self.observed()[source.KEY]["status"], "unavailable")

    def test_binding_coverage_flag_and_sealed_digest_cannot_be_omitted(self):
        self.select_binding_preservation()
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        raw = self.private.objects[key]
        baseline = json.loads(raw)
        baseline["measurement"].pop("bindings_sha256")
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        with self.assertRaisesRegex(ValueError, "protected ledger"):
            self.observed()
        self.private.objects[key] = raw
        self.selected.pop("preserve_bindings")
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.observed()

    def test_binding_change_after_policy_probe_remains_a_failure(self):
        self.select_binding_preservation()
        self.run_cleanup()
        self.revoke()
        original = source.profile

        def read_profile(selected, name, read):
            result = original(selected, name, read)
            if name == "probe":
                self.binding_entries.clear()
            return result

        with mock.patch.object(source, "profile", side_effect=read_profile):
            self.assertEqual(self.observed()[source.KEY]["status"], "changed")

    def test_binding_population_bound_and_unstable_pages_are_refused(self):
        self.select_binding_preservation(501)
        with self.assertRaisesRegex(ValueError, "population is incomplete"):
            source.bindings(self.selected, source.request)
        self.binding_entries = self.binding_entries[:1]
        calls = []

        def unstable(url, token, hosts):
            result = source.request(url, token, hosts)
            calls.append(url)
            self.binding_entries.clear()
            return result

        with self.assertRaisesRegex(ValueError, "changed during independent readback"):
            source.bindings(self.selected, unstable)
        self.assertEqual(len(calls), 2)

    def test_binding_cursor_loops_and_malformed_native_selections_are_refused(self):
        self.select_binding_preservation(50)
        page = {"items": copy.deepcopy(self.binding_entries), "next_cursor": self.binding_entries[-1]["id"]}
        with self.assertRaisesRegex(ValueError, "cursor or ordered population"):
            source.bindings(self.selected, lambda *args: (200, page))
        for desired in (None, {}, {**self.binding_entries[0]["selection"], "connection_ref": {"kind": "secret", "id": "unsafe"}}):
            page = {"items": [{**self.binding_entries[0], "selection": desired}], "next_cursor": None}
            with self.subTest(desired=desired), self.assertRaisesRegex(ValueError, "source and connection selection"):
                source.bindings(self.selected, lambda *args: (200, page))

    def test_binding_selection_requires_explicit_opt_in_before_effects(self):
        for flag in (False, 1, "true", None):
            self.selected["preserve_bindings"] = flag
            with self.subTest(flag=flag), self.assertRaisesRegex(ValueError, "pinned results"):
                source.selection(self.selected)
        self.assertEqual(self.requests, [])

    def test_current_denial_keeps_control_data_readable_without_full_acceptance(self):
        self.run_cleanup()
        self.revoke()
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["status"], "verified")
        self.assertEqual(shared_state_source.cleanup_outcome(cleanup), "not-run")
        self.assertNotIn("fixture-secret", json.dumps(cleanup))
        self.assertNotIn("probe-user", json.dumps(cleanup))
        self.assertEqual(len(self.deletions), 1)

    def test_readable_result_after_native_profile_denial_is_a_violation(self):
        self.run_cleanup("manual", "failure")
        self.profile_allowed["probe-user"] = False
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["status"], "violation")
        self.assertEqual(shared_state_source.cleanup_outcome(cleanup), "fail")

    def test_unchanged_permissions_are_not_reported_as_revocation_proof(self):
        self.run_cleanup()
        self.assertEqual(self.observed()[source.KEY]["status"], "not-exercised")

    def test_foreign_user_expired_token_and_generic_404_cannot_supply_denial_proof(self):
        self.run_cleanup()
        self.revoke()
        token = self.selected["probe"]["authorization"]
        for identity in (None, ("foreign-tenant", "probe-user"), ("example-tenant", "foreign-user")):
            with self.subTest(identity=identity):
                self.identities[token] = identity
                self.assertEqual(self.observed()[source.KEY]["status"], "unavailable")
        self.identities[token] = ("example-tenant", "probe-user")
        self.responses["/v1/products/example-product/projects/example-project"] = (404, {"detail": "Not Found"})
        self.assertEqual(self.observed()[source.KEY]["status"], "unavailable")

    def test_rotated_bearer_requires_the_same_independently_read_user(self):
        self.run_cleanup()
        self.revoke()
        self.selected["probe"]["authorization"] = "Bearer rotated-fixture-secret"
        self.identities[self.selected["probe"]["authorization"]] = ("example-tenant", "probe-user")
        self.assertEqual(self.observed()[source.KEY]["status"], "verified")
        self.identities[self.selected["probe"]["authorization"]] = ("example-tenant", "control-user")
        self.assertEqual(self.observed()[source.KEY]["status"], "unavailable")

    def test_changed_profile_produces_failure(self):
        self.run_cleanup()
        self.native_profile["configuration"]["basic"]["name"] = "Changed product"
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["status"], "changed")
        self.assertEqual(shared_state_source.cleanup_outcome(cleanup), "fail")

    def test_changed_retained_result_produces_failure(self):
        self.run_cleanup()
        self.snapshot["facts"][1]["amount"] = "11.00"
        self.policy.clear()
        self.policy.update(results_tests.shared_policy(self.snapshot))
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["status"], "changed")
        self.assertEqual(shared_state_source.cleanup_outcome(cleanup), "fail")

    def test_restart_and_lost_ack_preserve_the_precleanup_baseline(self):
        self.private.lost_ack = True
        self.interrupted = 1
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.run_cleanup()
        baseline = self.record[source.FIELD]
        self.revoke()
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.private.objects), self.private.parent
        self.private = fresh
        self.requests.clear()
        self.run_cleanup()
        self.assertEqual(self.requests, [])
        self.assertEqual(self.record[source.FIELD], baseline)
        self.assertEqual(self.observed()[source.KEY]["status"], "verified")
        self.assertEqual(len(self.deletions), 1)

    def test_unavailable_baseline_keeps_cleanup_reachable_and_cannot_be_recaptured(self):
        self.responses["/auth/me"] = (503, {"error": "fixture outage"})
        self.run_cleanup()
        self.assertIn("finalization_complete", self.record)
        self.responses.clear()
        self.requests.clear()
        self.run_cleanup()
        self.assertEqual(self.observed()[source.KEY]["status"], "unavailable")
        self.assertEqual(self.requests, [])

    def test_interrupted_baseline_is_not_replaced_by_postcleanup_observations(self):
        with mock.patch.object(source, "baseline_read", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_cleanup()
        self.assertEqual(self.deletions, [])
        self.run_cleanup()
        self.assertEqual(self.observed()[source.KEY]["status"], "unavailable")

    def test_malformed_result_references_do_not_prevent_cleanup(self):
        gateway = self.selected["served"]["gateway"]
        _, result = source.request(gateway["url"], self.selected["control"]["authorization"], gateway["allowed_hosts"])
        result["contexts"][0]["subject_ref"]["record_id"] = []
        self.responses[urlsplit(gateway["url"]).path] = 200, result
        self.run_cleanup()
        self.assertIn("finalization_complete", self.record)
        self.assertEqual(self.observed()[source.KEY]["status"], "unavailable")

    def test_changed_selection_missing_baseline_and_tampered_receipt_refuse(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        raw = self.private.objects.pop(key)
        with self.assertRaisesRegex(ValueError, "protected ledger"):
            self.observed()
        baseline = json.loads(raw)
        baseline["measurement"]["result_sha256"] = "f" * 64
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        with self.assertRaisesRegex(ValueError, "protected ledger"):
            self.observed()
        self.private.objects[key] = raw
        self.selected["probe"]["user_id"] = "another-user"
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            self.observed()

    def test_foreign_url_and_same_user_are_refused_before_reads(self):
        self.selected["probe"]["user_id"] = "control-user"
        with self.assertRaisesRegex(ValueError, "distinct users"):
            source.selection(self.selected)
        self.selected["probe"]["user_id"] = "probe-user"
        self.selected["served"]["gateway"]["url"] = "https://foreign.example.test/auth/me"
        with self.assertRaisesRegex(ValueError, "exact native results URL"):
            source.selection(self.selected)
        self.assertEqual(self.requests, [])

    def test_protected_observation_cannot_be_omitted_from_readback(self):
        self.run_cleanup()
        self.sources.pop(source.KEY)
        with self.assertRaisesRegex(ValueError, "observation differs from protected"):
            self.observed()
        with mock.patch.object(infrastructure_source.finalize, "revision", return_value=self.revision), \
                mock.patch.object(infrastructure_source.finalize, "aws", self.aws):
            with self.assertRaisesRegex(ValueError, "independent private cleanup readback"):
                infrastructure_source.collect({"source_revision": self.revision}, self.revision, "finalized")

    def test_inconsistent_receipt_fields_are_refused(self):
        self.run_cleanup()
        self.revoke()
        cleanup = self.observed()
        for field, value in (("scope", "full-cleanup"), ("selection_sha256", "foreign"),
                             ("baseline_sha256", None), ("status", "pass"), ("readback_sha256", None)):
            altered = copy.deepcopy(cleanup)
            altered[source.KEY][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "measurement is invalid"):
                shared_state_source.cleanup_outcome(altered)

    def test_redirect_server_error_and_oversize_are_not_denials(self):
        for status in (302, 401, 403, 500):
            with self.subTest(status=status):
                self.responses["/auth/me"] = status, {"error": "unavailable"}
                with self.assertRaisesRegex(ValueError, "unavailable"):
                    source.request("https://gateway.example.test/auth/me", self.selected["control"]["authorization"],
                                   ["gateway.example.test"])
        self.responses["/auth/me"] = 200, {"value": "x" * (source.native_source.MAX_RESPONSE + 1)}
        with self.assertRaisesRegex(ValueError, "response bound"):
            source.request("https://gateway.example.test/auth/me", self.selected["control"]["authorization"],
                           ["gateway.example.test"])


if __name__ == "__main__":
    unittest.main()
