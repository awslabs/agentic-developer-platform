import unittest

from l5_services.configuration_population import configuration_options, populate_settings


class ConfigurationPopulationTests(unittest.TestCase):
    def setUp(self):
        self.profile_ref = self.reference("product", "product-a", "7", "adp.profile")
        self.repository = self.reference("repository_commit", "repo-a", "sha-a")
        self.document = self.reference("document", "doc-a", "revision-a", "connection-b")
        self.profile = {
            "tenant_id": "tenant-a", "product_id": "product-a", "project_id": "project-a", "revision": 7,
            "product": {"purpose": "Review the design"},
            "configuration": {
                "basic": {"repositories": [self.repository], "documents": [self.document]},
                "governance": {"data_classification": "internal"},
            },
        }
        self.sources = {
            "coverage": "complete", "next_cursor": None,
            "items": [
                {"connection_ref": {"kind": "credential", "id": "connection-a"}, "resources": [self.repository]},
                {"connection_ref": {"kind": "credential", "id": "connection-b"},
                 "record_ref": self.reference("connection", "connection-b", "2", "connection-b"),
                 "resources": [self.document]},
            ],
        }

    def reference(self, kind, identifier, revision, connection="connection-a"):
        return {
            "tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": connection,
            "record_type": kind, "record_id": identifier, "record_revision": revision,
        }

    def test_inherits_pinned_values_without_guessing_connection(self):
        settings, inherited = populate_settings(self.profile, self.profile_ref, self.sources, {})
        self.assertEqual(settings["profile_ref"], self.profile_ref)
        self.assertEqual(settings["source_refs"], [self.repository, self.document])
        self.assertEqual(settings["purpose"], "Review the design")
        self.assertEqual(settings["classification"], "internal")
        self.assertEqual(inherited, ["purpose", "classification", "source_refs"])
        self.assertNotIn("connection_ref", settings)
        settings["source_refs"].clear()
        self.assertEqual(self.profile["configuration"]["basic"]["repositories"], [self.repository])

    def test_explicit_selections_override_only_the_chosen_fields(self):
        connection = self.reference("connection", "connection-b", "2", "connection-b")
        settings, inherited = populate_settings(self.profile, self.profile_ref, self.sources, {
            "source_refs": [self.document], "connection_ref": connection, "classification": "confidential",
            "exclusions": ["old-path/"],
            "overrides": [
                {"field": "source_refs", "value": [self.document], "reason": "Exclude the old repository"},
                {"field": "connection_ref", "value": connection, "reason": "Use document connection"},
                {"field": "classification", "value": "confidential", "reason": "Review privately"},
            ],
        })
        self.assertEqual(settings["source_refs"], [self.document])
        self.assertEqual(settings["connection_ref"], connection)
        self.assertEqual(settings["classification"], "confidential")
        self.assertEqual(settings["exclusions"], ["old-path/"])
        self.assertEqual(len(settings["overrides"]), 3)
        self.assertEqual(inherited, ["purpose"])

    def test_foreign_and_unauthorized_references_are_not_inherited_or_selectable(self):
        foreign = {**self.repository, "tenant_id": "tenant-b"}
        self.profile["configuration"]["basic"]["repositories"].append(foreign)
        self.sources["items"][0]["resources"] = []
        settings, _ = populate_settings(self.profile, self.profile_ref, self.sources, {})
        self.assertEqual(settings["source_refs"], [self.document])
        for choices in ({"source_refs": [foreign]}, {"source_refs": [self.repository]},
                        {"connection_ref": self.reference("connection", "unlisted", "1")}):
            with self.subTest(choices=choices), self.assertRaises(ValueError):
                populate_settings(self.profile, self.profile_ref, self.sources, choices)

    def test_profile_revision_and_source_coverage_must_be_current(self):
        with self.assertRaises(ValueError):
            populate_settings(self.profile, {**self.profile_ref, "record_revision": "6"}, self.sources, {})
        with self.assertRaises(ValueError):
            populate_settings(self.profile, self.profile_ref, {**self.sources, "coverage": "partial"}, {})
        with self.assertRaises(ValueError):
            populate_settings(self.profile, self.profile_ref, self.sources, {"provider_credentials": "not allowed"})
        with self.assertRaises(ValueError):
            populate_settings(self.profile, self.profile_ref, self.sources, {"classification": "restricted"})
        with self.assertRaises(ValueError):
            populate_settings(self.profile, self.profile_ref, self.sources, {"overrides": [
                {"field": "classification", "reason": "fake", "value": "restricted"}]})

    def test_options_do_not_invent_connections_or_expose_incomplete_sources(self):
        options = configuration_options(self.profile, self.sources)
        self.assertEqual(options["connections"], [self.reference("connection", "connection-b", "2", "connection-b")])
        self.assertEqual(options["sources"], [self.repository, self.document])
        self.assertIn("region_options_unavailable", options["unavailable_reasons"])
        incomplete = configuration_options(self.profile, {**self.sources, "next_cursor": "next"})
        self.assertEqual(incomplete["connections"], [])
        self.assertEqual(incomplete["sources"], [])
        self.assertIn("source_coverage_incomplete", incomplete["unavailable_reasons"])
        missing = configuration_options(self.profile, {**self.sources, "items": [self.sources["items"][0]]})
        self.assertEqual(missing["connections"], [])
        self.assertIn("connection_revision_unavailable", missing["unavailable_reasons"])

    def test_connection_revision_and_scope_must_match_authorized_identity(self):
        connection = self.reference("connection", "connection-b", "2", "connection-b")
        for invalid in (
            {**connection, "record_revision": "3"},
            {**connection, "tenant_id": "foreign"},
            {**connection, "record_type": "credential"},
            {**connection, "source_connection_id": "connection-a"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                populate_settings(self.profile, self.profile_ref, self.sources, {
                    "connection_ref": invalid,
                    "overrides": [{"field": "connection_ref", "value": invalid, "reason": "Explicit choice"}],
                })
        invalid_sources = {**self.sources, "items": [
            self.sources["items"][0], {**self.sources["items"][1], "record_ref": {**connection, "record_revision": "latest"}},
        ]}
        self.assertEqual(configuration_options(self.profile, invalid_sources)["connections"], [])
