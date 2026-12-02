"""Exercise AWS configuration failures before any deployment settings escape."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "modules/insights/scripts/read_deployment_config.py"
spec = importlib.util.spec_from_file_location("deployment_config", SCRIPT)
config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(config)


class DeploymentConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = {"ADP_ACCOUNT_ID": "000000000000", "AWS_REGION": "us-east-1",
                    "ADP_ENVIRONMENT": "dev", "ADP_STAGE": "infra",
                    "RUNNER_TEMP": self.temp.name,
                    "GITHUB_ENV": str(Path(self.temp.name) / "github-env")}
        settings = {name: "" for name in config.SETTINGS.values()}
        settings.update({name: "false" for name in config.BOOLEAN_SETTINGS})
        settings.update({name: "{}" for name in config.JSON_SETTINGS})
        settings["ADP_INSIGHTS_ADDITIONAL_CELL_IDS"] = "[]"
        self.document = {"schema_version": 1, "account_id": "000000000000",
                         "region": "us-east-1", "environment": "dev", "settings": settings}
        self.parameter = {
            "Name": "/adp/dev/insights/deployment-config", "Type": "String", "Version": 2,
            "ARN": "arn:aws:ssm:us-east-1:000000000000:parameter/adp/dev/insights/deployment-config",
        }

    def response(self, command):
        self.assertEqual(command, (
            "aws", "ssm", "get-parameter", "--name", "/adp/dev/insights/deployment-config",
            "--region", "us-east-1", "--output", "json"))
        return json.dumps({"Parameter": {**self.parameter, "Value": json.dumps(self.document)}}).encode()

    def assert_blocked(self, read=None):
        with self.assertRaises((ValueError, KeyError, TypeError)):
            config.configure(self.env, read=read or self.response)
        self.assertFalse(Path(self.env["GITHUB_ENV"]).exists())
        self.assertFalse((Path(self.temp.name) / "insights-deployment-config").exists())

    def test_snapshot_export_and_private_version_receipt(self):
        value = 'https://example.invalid/api?value=$(touch /tmp/never-execute)'
        self.document["settings"]["ADP_INSIGHTS_GATEWAY_URL"] = value
        boundaries = json.dumps({"arn:aws:iam::000000000000:role/adp-dev-insights-emitter":
                                 "arn:aws:iam::000000000000:policy/adp-dev-insights-emitter-ceiling"})
        self.document["settings"]["ADP_INSIGHTS_ROLE_BOUNDARIES"] = boundaries
        result = config.configure(self.env, read=self.response)
        exported = dict(line.split("=", 1) for line in Path(self.env["GITHUB_ENV"]).read_text().splitlines())
        self.assertEqual(exported["TF_VAR_insights_gateway_url"], value)
        self.assertEqual(exported["TF_VAR_deployment_role_boundaries"], boundaries)
        self.assertEqual(set(exported), set(config.SETTINGS))
        receipt = Path(self.temp.name) / "insights-deployment-config/receipt.json"
        self.assertEqual(json.loads(receipt.read_text()), result)
        self.assertEqual(result["version"], 2)
        self.assertEqual(len(result["sha256"]), 64)
        self.assertNotIn(value, receipt.read_text())
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def test_legacy_snapshot_defaults_to_no_additional_cells(self):
        del self.document["settings"]["ADP_INSIGHTS_ADDITIONAL_CELL_IDS"]
        config.configure(self.env, read=self.response)
        exported = Path(self.env["GITHUB_ENV"]).read_text()
        self.assertIn("TF_VAR_insights_additional_cell_ids=[]", exported)

    def test_additional_cells_are_validated(self):
        for value in ('{}', '["cell-a","cell-a"]', '["primary"]', '["../cell"]', '[1]'):
            with self.subTest(value=value):
                self.document["settings"]["ADP_INSIGHTS_ADDITIONAL_CELL_IDS"] = value
                self.assert_blocked()

    def test_denied_read_does_not_use_inherited_settings(self):
        self.env["TF_VAR_insights_gateway_url"] = "https://stale.example.invalid"

        def denied(command):
            raise ValueError("access denied")

        self.assert_blocked(denied)

    def test_existing_snapshot_supports_ordinary_rollout_without_service_authority(self):
        for name in config.SERVICE_SETTINGS:
            del self.document["settings"][name]
        config.configure(self.env, read=self.response)
        exported = dict(line.split("=", 1) for line in Path(self.env["GITHUB_ENV"]).read_text().splitlines())
        self.assertEqual(exported["TF_VAR_insights_service_gateway_url"], "")
        self.assertEqual(exported["TF_VAR_insights_export_gateway_url"], "")

    def test_continuous_release_requires_both_service_authorities(self):
        self.env["ADP_STAGE"] = "continuous"
        for target, name in config.SETTINGS.items():
            if target.startswith("ADP_CONTINUOUS_"):
                self.document["settings"][name] = "configured"
        self.document["settings"]["ADP_INSIGHTS_SERVICE_GATEWAY_URL"] = "https://service.example/dev"
        self.assert_blocked()

    def test_partial_service_authority_schema_is_rejected(self):
        del self.document["settings"]["ADP_INSIGHTS_EXPORT_GATEWAY_URL"]
        self.assert_blocked()

    def test_existing_snapshot_does_not_register_a_controller(self):
        del self.document["settings"]["ADP_INSIGHTS_CONTROLLER_TENANT_ID"]
        config.configure(self.env, read=self.response)
        exported = dict(line.split("=", 1) for line in Path(self.env["GITHUB_ENV"]).read_text().splitlines())
        self.assertEqual(exported["TF_VAR_insights_controller_tenant_id"], "")

    def test_controller_tenant_comes_only_from_aws_snapshot(self):
        self.env["TF_VAR_insights_controller_tenant_id"] = "unselected-tenant"
        self.document["settings"]["ADP_INSIGHTS_CONTROLLER_TENANT_ID"] = "selected-tenant"
        config.configure(self.env, read=self.response)
        exported = dict(line.split("=", 1) for line in Path(self.env["GITHUB_ENV"]).read_text().splitlines())
        self.assertEqual(exported["TF_VAR_insights_controller_tenant_id"], "selected-tenant")

    def test_existing_snapshot_does_not_gain_continuous_iam_admission(self):
        del self.document["settings"]["ADP_INSIGHTS_CONTINUOUS_IAM_ADMITTED"]
        self.env["TF_VAR_insights_continuous_iam_admitted"] = "true"
        config.configure(self.env, read=self.response)
        exported = dict(line.split("=", 1) for line in Path(self.env["GITHUB_ENV"]).read_text().splitlines())
        self.assertEqual(exported["TF_VAR_insights_continuous_iam_admitted"], "false")

    def test_continuous_iam_admission_comes_only_from_aws_snapshot(self):
        self.document["settings"]["ADP_INSIGHTS_CONTINUOUS_IAM_ADMITTED"] = "true"
        config.configure(self.env, read=self.response)
        exported = dict(line.split("=", 1) for line in Path(self.env["GITHUB_ENV"]).read_text().splitlines())
        self.assertEqual(exported["TF_VAR_insights_continuous_iam_admitted"], "true")

    def test_continuous_iam_admission_rejects_non_boolean_setting(self):
        self.document["settings"]["ADP_INSIGHTS_CONTINUOUS_IAM_ADMITTED"] = "admitted"
        self.assert_blocked()

    def test_rejects_wrong_parameter_target_type_or_version(self):
        baseline = copy.deepcopy(self.parameter)
        for key, value in [("Name", "/adp/prod/insights/deployment-config"),
                           ("ARN", self.parameter["ARN"].replace("000000000000", "111111111111")),
                           ("Type", "SecureString"), ("Version", 0), ("Version", True)]:
            with self.subTest(key=key, value=value):
                self.parameter = {**baseline, key: value}
                self.assert_blocked()

    def test_rejects_wrong_document_target_or_schema(self):
        baseline = copy.deepcopy(self.document)
        for key, value in [("account_id", "111111111111"), ("region", "us-west-2"),
                           ("environment", "prod"), ("schema_version", True), ("schema_version", 2)]:
            with self.subTest(key=key):
                self.document = {**baseline, key: value}
                self.assert_blocked()

    def test_rejects_arbitrary_keys_and_missing_settings(self):
        self.document["settings"]["AWS_ACCESS_KEY_ID"] = "forbidden"
        self.assert_blocked()
        del self.document["settings"]["AWS_ACCESS_KEY_ID"]
        del self.document["settings"]["ADP_INSIGHTS_GATEWAY_URL"]
        self.assert_blocked()

    def test_rejects_environment_injection_and_invalid_types(self):
        for value in ["x\nAWS_ACCESS_KEY_ID=forbidden", "x\rADP_STAGE=infra", "\0", True, "x" * 4097]:
            with self.subTest(value_type=type(value).__name__):
                self.document["settings"]["ADP_INSIGHTS_GATEWAY_URL"] = value
                self.assert_blocked()

    def test_rejects_boolean_and_structured_setting_errors(self):
        baseline = copy.deepcopy(self.document)
        for key, value in [("ADP_INSIGHTS_ADMISSION_ENABLED", "yes"),
                           ("ADP_INSIGHTS_ROLE_BOUNDARIES", "[]"),
                           ("ADP_INSIGHTS_REGISTRY_HTTPS_ADDRESSES", '{"x":1,"x":2}')]:
            with self.subTest(key=key):
                self.document = copy.deepcopy(baseline)
                self.document["settings"][key] = value
                self.assert_blocked()

    def test_rejects_duplicate_response_keys_and_oversized_response(self):
        self.assert_blocked(lambda _: b'{"Parameter":{},"Parameter":{}}')
        self.assert_blocked(lambda _: b" " * 65537)
        self.assert_blocked(lambda _: b'{"Parameter":[]}')

    def test_rejects_oversized_parameter_value_and_extra_document_keys(self):
        self.assert_blocked(lambda _: json.dumps({"Parameter": {
            **self.parameter, "Value": " " * 8193}}).encode())
        self.document["ADP_SOURCE_REVISION"] = "unreviewed"
        self.assert_blocked()

    def test_incomplete_continuous_sources_cannot_export_any_setting(self):
        self.env["ADP_STAGE"] = "continuous"
        self.assert_blocked()

    def test_invalid_target_cannot_make_aws_read(self):
        self.env["ADP_ENVIRONMENT"] = "../prod"

        def must_not_read(command):
            self.fail("cloud read with invalid target")

        self.assert_blocked(must_not_read)

    def test_cli_failure_logs_no_values(self):
        executable = Path(self.temp.name) / "aws"
        executable.write_text('#!/bin/sh\nprintf "%s" "private-value-never-log" >&2\nexit 1\n')
        executable.chmod(0o700)
        env = {**os.environ, **self.env, "PATH": self.temp.name + os.pathsep + os.environ["PATH"]}
        result = subprocess.run([os.sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("private-value-never-log", result.stdout + result.stderr)
        self.assertFalse(Path(self.env["GITHUB_ENV"]).exists())


if __name__ == "__main__":
    unittest.main()
