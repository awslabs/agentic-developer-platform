import json
import unittest

from gitlab_e2e_secret import fixture_secret


class FixtureSecretTests(unittest.TestCase):
    def test_scalar_remains_unchanged(self):
        self.assertEqual(fixture_secret('existing-test-token', 1), 'existing-test-token')

    def test_mixed_registry_selects_existing_legacy_token_only(self):
        registry = {'version': 1, 'legacy_token': 'existing-test-token', 'projects': [{'project_id': 5, 'token': 'protected-test-token'}]}
        self.assertEqual(fixture_secret(json.dumps(registry), 1), 'existing-test-token')
        with self.assertRaisesRegex(ValueError, 'native human'):
            fixture_secret(json.dumps(registry), 5)

    def test_invalid_or_global_protected_registry_never_falls_back(self):
        for raw in ['{broken', '[]', '{"version":1}', json.dumps({'version': True, 'legacy_token': 'test', 'projects': []})]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                fixture_secret(raw, 1)
