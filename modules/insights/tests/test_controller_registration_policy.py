"""Keep the controller registration prerequisite confined to one service key."""

import json
from pathlib import Path
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "deploy.sh"


class ControllerRegistrationPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = subprocess.run([
            "bash", str(SCRIPT), "--bootstrap-ci", "--env", "dev", "--region", "us-east-1",
            "--account", "000000000000", "--kms-key-arn",
            "arn:aws:kms:us-east-1:000000000000:key/00000000-0000-0000-0000-000000000001",
        ], capture_output=True, text=True, check=True)
        cls.statements = {s.get("Sid"): s for s in json.loads(result.stdout)["Statement"]}

    def test_registry_discovery_does_not_add_other_parameters_or_tables(self):
        self.assertEqual(self.statements["InsightsRegistryParameter"], {
            "Sid": "InsightsRegistryParameter", "Effect": "Allow", "Action": "ssm:GetParameter",
            "Resource": "arn:aws:ssm:us-east-1:000000000000:parameter/adp/dev/gateway/agent-registry-table",
        })
        self.assertEqual(self.statements["InsightsRegistryMetadata"], {
            "Sid": "InsightsRegistryMetadata", "Effect": "Allow",
            # aws_dynamodb_table in the pinned AWS provider reads all four,
            # even when the configuration consumes only its ARN and key schema.
            "Action": ["dynamodb:DescribeTable", "dynamodb:DescribeContinuousBackups",
                       "dynamodb:DescribeTimeToLive", "dynamodb:ListTagsOfResource"],
            "Resource": "arn:aws:dynamodb:us-east-1:000000000000:table/bedrockgw-dev-agent-registry",
        })

    def test_registration_cannot_write_other_service_keys_or_omit_the_key(self):
        entry = self.statements["InsightsControllerRegistration"]
        self.assertEqual(entry["Effect"], "Allow")
        self.assertEqual(entry["Resource"], "arn:aws:dynamodb:us-east-1:000000000000:table/bedrockgw-dev-agent-registry")
        # The provider updates an existing item using UpdateItem, not PutItem.
        self.assertEqual(set(entry["Action"]), {
            "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem",
        })
        self.assertEqual(entry["Condition"], {
            "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["adp-dev-insights-controller"]},
            "Null": {"dynamodb:LeadingKeys": "false"},
        })


if __name__ == "__main__":
    unittest.main()
