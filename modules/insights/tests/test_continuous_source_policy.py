"""Contract for reading continuous inputs from the bucket-key encrypted store."""

import json
from pathlib import Path
import subprocess
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "deploy.sh"


def render(account="000000000000", region="us-east-1"):
    key = f"arn:aws:kms:{region}:{account}:key/00000000-0000-0000-0000-000000000001"
    result = subprocess.run([
        "bash", str(SCRIPT), "--bootstrap-ci", "--env", "dev", "--region", region,
        "--account", account, "--kms-key-arn", key,
    ], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)["Statement"], key


def actions(statement):
    value = statement["Action"]
    return {value} if isinstance(value, str) else set(value)


class ContinuousSourcePolicyTest(unittest.TestCase):
    def test_source_reader_has_decrypt_for_the_selected_key(self):
        for account, region in (("000000000000", "us-east-1"), ("111111111111", "us-west-2")):
            with self.subTest(account=account, region=region):
                statements, key = render(account, region)
                decrypt = [s for s in statements if "kms:Decrypt" in actions(s)]
                self.assertEqual(len(decrypt), 1)
                self.assertEqual(decrypt[0]["Effect"], "Allow")
                self.assertEqual(actions(decrypt[0]), {"kms:Decrypt"})
                self.assertEqual(decrypt[0]["Resource"], key)
                # S3 Bucket Keys use the bucket ARN, not an object ARN, as
                # their encryption context. ViaService excludes direct KMS use.
                self.assertEqual(decrypt[0]["Condition"], {"StringEquals": {
                    "kms:ViaService": f"s3.{region}.amazonaws.com",
                    "kms:EncryptionContext:aws:s3:arn": "arn:aws:s3:::adp-dev-insights-evidence",
                }})

    def test_decryption_does_not_expand_the_source_object_scope(self):
        statements, _ = render()
        source = next(s for s in statements if s.get("Sid") == "ContinuousSourceRead")
        self.assertEqual(actions(source), {"s3:GetObject"})
        self.assertEqual(source["Resource"], "arn:aws:s3:::adp-dev-insights-evidence/continuous/v1/*")

    def test_source_reads_do_not_grant_kms_encryption_or_unrestricted_key_use(self):
        statements, _ = render()
        granted = set().union(*(actions(s) for s in statements if s["Effect"] == "Allow"))
        self.assertTrue(granted.isdisjoint({"kms:*", "kms:Encrypt", "kms:GenerateDataKey", "kms:ReEncrypt*"}))


if __name__ == "__main__":
    unittest.main()
