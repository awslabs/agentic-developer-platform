"""Guard optional OAuth provider registration and the no-secret-in-state contract."""

import re
import unittest
from pathlib import Path


INFRA = Path(__file__).resolve().parents[1] / "infra"


class OAuthProviderTests(unittest.TestCase):
    def test_identity_providers_use_secret_references_and_write_only_ids(self):
        source = (INFRA / "oauth-providers.tf").read_text()
        for name, vendor in (("github", "GithubOauth2"), ("atlassian", "AtlassianOauth2"), ("slack", "SlackOauth2")):
            self.assertRegex(source, rf"\b{name}\s+=\s+\"{vendor}\"")
            self.assertIn(f'{name}_oauth2_provider_config', source)
        self.assertIn('ephemeral "aws_secretsmanager_secret_version"', source)
        self.assertEqual(source.count("client_id_wo "), 3)
        self.assertEqual(source.count('client_secret_source          = "EXTERNAL"'), 3)
        self.assertEqual(source.count('json_key  = "client_secret"'), 3)
        self.assertNotIn("client_secret_wo", source)
        self.assertIn('for_each                   = var.oauth_provider_secret_ids', source)

    def test_optional_provider_setup_requires_all_three_apps(self):
        source = (INFRA / "variables.tf").read_text()
        self.assertIn('toset(["github", "atlassian", "slack"])', source)
        self.assertIn('variable "oauth_provider_credentials_version"', source)
        self.assertIn('variable "oauth_return_url"', source)
        workload = (INFRA / "oauth-providers.tf").read_text()
        self.assertIn('resource "aws_bedrockagentcore_workload_identity" "oauth_user"', workload)
        self.assertIn('allowed_resource_oauth2_return_urls = [var.oauth_return_url]', workload)


if __name__ == "__main__":
    unittest.main()
