"""Selected providers change required coverage, never evidence quality."""

import copy
import unittest
from unittest.mock import patch

import test_release_contract as context_fixture
import test_workload_admission as workload_fixture


release = workload_fixture.release
EXPECTED_FEEDS = {
    "github.story_history", "gitlab.story_history", "github.pipeline_runs", "gitlab.pipeline_runs",
    "github.ci_reports", "gitlab.ci_reports", "github.deployment_observation", "gitlab.deployment_observation",
    "adp.delivery", "adp.usage",
}


class ProviderScopeTest(unittest.TestCase):
    def setUp(self):
        self.fixture = workload_fixture.ContinuousReleaseTest()
        self.fixture.setUp()
        self.env = self.fixture.env | {"ADP_CONTINUOUS_PROVIDERS": "github,gitlab"}
        self.fixture.source["providers"] = ["github", "gitlab"]
        self.fixture.checks["providers"] = ["github", "gitlab"]
        self.fixture.source["feed_bindings"] = [row for row in self.fixture.source["feed_bindings"]
                                                 if row["feed"] != "jira.issue_snapshot"]
        self.fixture.checks["feeds"] = [row for row in self.fixture.checks["feeds"] if row["id"] != "jira.issue_snapshot"]
        self.frontend = patch.object(release, "frontend_release", return_value={"source_revision": "a" * 40})
        self.frontend.start()
        self.addCleanup(self.frontend.stop)

    def test_github_gitlab_qualifies_without_jira_and_records_native_scope(self):
        result = release.verify(self.env, self.fixture.read)
        delivery, summary = release.evidence_documents(self.env, result)
        self.assertEqual({row["id"] for row in summary["feeds"]}, EXPECTED_FEEDS)
        self.assertEqual(summary["providers"], ["github", "gitlab"])
        self.assertEqual({row["id"] for row in delivery["checks"]}, set(release.CHECKS))
        self.assertEqual(delivery["cleanup"], "passed")
        context, _ = context_fixture.evidence_module.evidence(context_fixture.ENV | {
            "ADP_INPUT_STAGE": "continuous", "ADP_INPUT_CONTINUOUS_PROVIDERS": "github,gitlab",
        }, context_fixture.read)
        self.assertEqual(context["inputs"]["continuous_providers"], "github,gitlab")

    def test_every_selected_feed_requires_source_binding_and_verified_evidence(self):
        for feed in sorted(EXPECTED_FEEDS):
            original = copy.deepcopy(self.fixture.source["feed_bindings"])
            self.fixture.source["feed_bindings"] = [row for row in original if row["feed"] != feed]
            with self.subTest(feed=feed, phase="source"), self.assertRaisesRegex(ValueError, "incomplete"):
                release.preflight(self.env, self.fixture.read)
            self.fixture.source["feed_bindings"] = original
            row = next(row for row in self.fixture.checks["feeds"] if row["id"] == feed)
            row["evidence_verified"] = False
            with self.subTest(feed=feed, phase="evidence"), self.assertRaisesRegex(ValueError, "incomplete"):
                release.verify(self.env, self.fixture.read)
            row["evidence_verified"] = True

    def test_default_and_explicit_jira_scope_still_require_jira(self):
        for env in (self.fixture.env, self.env | {"ADP_CONTINUOUS_PROVIDERS": "github,gitlab,jira"}):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                release.preflight(env, self.fixture.read)
        original = workload_fixture.ContinuousReleaseTest()
        original.setUp()
        result = release.verify(original.env, original.read)
        _, summary = release.evidence_documents(original.env, result)
        self.assertIn("jira.issue_snapshot", {row["id"] for row in summary["feeds"]})

    def test_scope_cannot_be_inferred_from_missing_or_changed_inputs(self):
        for document in (self.fixture.source, self.fixture.checks):
            for value in (None, [], ["github"], ["github", "gitlab", "jira"], ["gitlab", "github"], ["github", "gitlab", "gitlab"]):
                document["providers"] = value
                with self.subTest(value=value), self.assertRaises(ValueError):
                    release.verify(self.env, self.fixture.read)
            del document["providers"]
            with self.assertRaises(ValueError):
                release.verify(self.env, self.fixture.read)
            document["providers"] = ["github", "gitlab"]
        for value in ("", "github", "gitlab", "github,gitlab,adp", "github,gitlab,unknown"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                release.preflight(self.env | {"ADP_CONTINUOUS_PROVIDERS": value}, self.fixture.read)

    def test_all_continuous_checks_and_cleanup_remain_required(self):
        for check in release.CHECKS:
            observation = self.fixture.checks["observations"].pop(check)
            with self.subTest(check=check), self.assertRaisesRegex(ValueError, "incomplete"):
                release.verify(self.env, self.fixture.read)
            self.fixture.checks["observations"][check] = observation
        self.fixture.checks["cleanup"] = "failed"
        with self.assertRaisesRegex(ValueError, "incomplete"):
            release.verify(self.env, self.fixture.read)

    def test_summary_cannot_change_scope_after_verification(self):
        result = release.verify(self.env, self.fixture.read)
        with self.assertRaisesRegex(ValueError, "provider scope"):
            release.evidence_documents(self.fixture.env, result)
        result["feeds"][0]["evidence_verified"] = False
        with self.assertRaisesRegex(ValueError, "predicate"):
            release.evidence_documents(self.env, result)


if __name__ == "__main__":
    unittest.main()
