import unittest

from l5_services.configuration_readiness import assess_readiness, effective_monitoring


class ConfigurationReadinessTests(unittest.TestCase):
    def setUp(self):
        self.document = {"record_type": "document", "record_id": "doc-a"}
        self.repository = {"record_type": "repository_commit", "record_id": "repo-a"}
        self.connection = {"record_type": "connection", "record_id": "connection-a"}
        self.settings = {
            "profile_ref": {"record_revision": "7"}, "purpose": "Review", "classification": "internal",
            "source_refs": [self.document, self.repository], "connection_ref": self.connection,
            "region": "us-east-1", "capabilities": ["threat_model", "code_review"],
            "enabled": False, "limits": {"deadline_seconds": 3600}, "triggers": [],
        }
        self.binding = {
            "binding_id": "binding-a", "configuration_id": "configuration-a", "state": "ready",
            "connection_ref": self.connection,
        }
        self.trigger = {
            "trigger_id": "trigger-a", "kind": "document_revision", "enabled": True,
            "capability": "threat_model", "binding_id": "binding-a", "source_refs": [self.document],
        }

    def assess(self, bindings=None, *, delegation_active=True):
        return assess_readiness(self.settings, "configuration-a", bindings or [], delegation_active=delegation_active)

    def test_disabled_draft_reports_missing_choices_without_binding_or_provider_calls(self):
        self.settings.pop("connection_ref")
        self.settings.pop("region")
        self.settings.pop("limits")
        state, gaps, monitoring = self.assess(delegation_active=False)
        self.assertEqual(state, "disabled")
        self.assertEqual(gaps, ["connection_ref", "region", "limits", "execution_delegation"])
        self.assertEqual(monitoring, {"poll_interval_seconds": 600, "poll_grace_seconds": 300})
        self.assertNotIn("stall_after_seconds", monitoring)
        self.assertNotIn("monitoring", self.settings)

    def test_ready_trigger_requires_owned_binding_and_compatible_source(self):
        self.settings["enabled"] = True
        self.settings["triggers"] = [self.trigger]
        state, gaps, _ = self.assess([self.binding])
        self.assertEqual((state, gaps), ("ready", []))
        for binding in ({**self.binding, "configuration_id": "configuration-other"},
                        {**self.binding, "state": "suspended"},
                        {**self.binding, "connection_ref": {"record_id": "other"}}):
            with self.subTest(binding=binding), self.assertRaises(ValueError):
                self.assess([binding])
        with self.assertRaises(ValueError):
            self.assess([self.binding], delegation_active=False)
        self.trigger["source_refs"] = [self.repository]
        with self.assertRaises(ValueError):
            self.assess([self.binding])

    def test_enabled_targetless_trigger_and_schedule_are_rejected(self):
        self.settings["enabled"] = True
        self.settings["triggers"] = [{"kind": "manual", "enabled": True, "source_refs": []}]
        with self.assertRaises(ValueError):
            self.assess()
        self.settings["enabled"] = False
        self.settings["triggers"] = [{"kind": "manual", "enabled": False, "source_refs": []}]
        self.assertEqual(self.assess()[0], "disabled")
        self.settings["triggers"] = [{"kind": "schedule", "enabled": False}]
        with self.assertRaises(ValueError):
            self.assess()

    def test_incomplete_enabled_configuration_remains_needs_input(self):
        self.settings["enabled"] = True
        self.settings.pop("connection_ref")
        self.settings["source_refs"] = [self.document]
        state, gaps, _ = self.assess()
        self.assertEqual(state, "needs_input")
        self.assertEqual(gaps, ["connection_ref", "source_refs.code_review"])

    def test_monitoring_defaults_custom_thresholds_and_deadline(self):
        self.settings["monitoring"] = {"poll_interval_seconds": 120, "stall_after_seconds": 600}
        self.assertEqual(effective_monitoring(self.settings), {
            "poll_interval_seconds": 120, "poll_grace_seconds": 300, "stall_after_seconds": 600,
        })
        for policy in ({"poll_interval_seconds": True}, {"poll_grace_seconds": 59},
                       {"poll_interval_seconds": 800, "stall_after_seconds": 1000},
                       {"stall_after_seconds": 4000}, {"stall_after_seconds": 86401},
                       {"poll_interval_seconds": 600, "unknown": 1}):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                effective_monitoring({**self.settings, "monitoring": policy})
