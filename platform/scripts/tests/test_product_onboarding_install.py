"""Optional onboarding retains exact target settings and its profile dependency."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "platform/scripts"))
import product_onboarding_inputs as inputs

spec = importlib.util.spec_from_file_location("onboarding_upgrade_state", ROOT / "platform/scripts/upgrade-state.py")
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)
NAME = "/adp/dev/gateway/product-onboarding-enabled"


class OnboardingInputTests(unittest.TestCase):
    def scenario(self, directory, *, mode="", profile="true"):
        source = directory / "gateway.tfvars"
        source.write_text("")
        return argparse.Namespace(account="123456789012", region="us-east-1", environment="dev", mode=mode,
                                  receipt=directory / "receipt.json", var_file=source, preserved=None,
                                  resume=False, product_profile_selected=profile)

    def test_fresh_default_optional_and_explicit_dependency_before_receipt(self):
        for mode, profile, expected in (("", "false", "false"), ("on", "true", "true"), ("off", "false", "false")):
            with tempfile.TemporaryDirectory() as temporary:
                args = self.scenario(Path(temporary), mode=mode, profile=profile)
                self.assertEqual(inputs.prepare(args, read=lambda: {"InvalidParameters": [NAME]}), expected)
        with tempfile.TemporaryDirectory() as temporary:
            args = self.scenario(Path(temporary), mode="on", profile="false")
            with self.assertRaisesRegex(ValueError, "requires Product profiles"):
                inputs.prepare(args, read=lambda: {"InvalidParameters": [NAME]})
            self.assertFalse(args.receipt.exists())

    def test_live_legacy_selection_precedes_defaults_and_denied_reads_fail_closed(self):
        for value in (True, False):
            self.assertIs(inputs.choose("", value, {inputs.INPUT: not value}), value)
        with patch.object(inputs.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "AccessDenied")):
            with self.assertRaises(ValueError):
                inputs.read_live("us-east-1", "dev")

    def test_retention_in_source_and_portable_updates_uses_exact_owner(self):
        for portable in ("true", "false"):
            fixture = {"outputs": {"release_configuration": {"value": {inputs.INPUT: False}}}, "resources": [
                {"mode": "managed", "type": "aws_ssm_parameter", "name": inputs.INPUT,
                 "instances": [{"attributes": {"value": "true"}}]},
                {"mode": "managed", "module": "module.foreign", "type": "aws_ssm_parameter", "name": inputs.INPUT,
                 "instances": [{"attributes": {"value": "false"}}]},
            ]}
            with patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=portable):
                self.assertIs(state.release_settings(fixture, "gateway")[inputs.INPUT], True)
        fixture["resources"][0]["instances"][0]["attributes"]["value"] = "TRUE"
        with self.assertRaises(ValueError):
            inputs.retained_settings(fixture)

    def test_resume_retains_selected_value_and_requires_same_profile_dependency(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.scenario(Path(temporary), mode="on")
            self.assertEqual(inputs.prepare(args, read=lambda: {"InvalidParameters": [NAME]}), "true")
            args.resume = True
            read = lambda: {"Parameters": [{"Name": NAME, "Type": "String", "Value": "true"}]}
            self.assertEqual(inputs.prepare(args, read=read), "true")
            args.product_profile_selected = "false"
            with self.assertRaises(ValueError):
                inputs.prepare(args, read=read)
            args.product_profile_selected = "true"
            with self.assertRaisesRegex(ValueError, "changed during"):
                inputs.prepare(args, read=lambda: {"Parameters": [{"Name": NAME, "Type": "String", "Value": "false"}]})

    def test_update_rewrites_only_selected_preserved_input(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = self.scenario(Path(temporary), mode="on")
            args.preserved = Path(temporary) / "preserved.json"
            args.preserved.write_text(json.dumps({"product_profile_enabled": True, "unrelated": "retained"}))
            inputs.prepare(args, read=lambda: {"InvalidParameters": [NAME]})
            self.assertEqual(json.loads(args.preserved.read_text()),
                             {"product_profile_enabled": True, "unrelated": "retained", inputs.INPUT: True})

    def test_workflow_and_source_configuration_preserve_exact_boolean(self):
        document = {"format_version": "1.0", "values": {"root_module": {"resources": [
            {"address": "aws_ssm_parameter.product_onboarding_enabled", "mode": "managed", "values": {"value": "true"}},
        ]}}}
        self.assertEqual(inputs.retained_settings(inputs.from_show(document)), {inputs.INPUT: True})
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "gateway.tfvars"
            path.write_text("product_onboarding_enabled = true # selected\n")
            self.assertEqual(inputs.configuration(path), {inputs.INPUT: True})
            path.write_text("product_onboarding_enabled = var.dynamic\n")
            with self.assertRaises(ValueError):
                inputs.configuration(path)


if __name__ == "__main__":
    unittest.main()
