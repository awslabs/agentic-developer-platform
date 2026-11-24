"""Offline installer contract: correct profile/target, safe argv, no model calls."""

import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("bootstrap_model_defaults", ROOT / "platform/scripts/bootstrap-model-defaults.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class BootstrapTests(unittest.TestCase):
    def args(self, *extra):
        return module.parser().parse_args(["--expected-account", "111111111111", *extra])

    def test_same_profile_identity_is_forwarded_without_login_or_probe(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            self.assertNotIn("env", kwargs)  # preserve the operator's AWS_PROFILE
            if command[0] == "aws":
                return subprocess.CompletedProcess(
                    command, 0, json.dumps({"Account": "111111111111", "Arn": "arn:aws:sts::111111111111:assumed-role/operator/session"}), ""
                )
            self.assertNotIn("shell", kwargs)
            return subprocess.CompletedProcess(command, 0, json.dumps({"configured": True, "status": "initialized", "runtime_verified": False}), "")

        with patch.object(module.subprocess, "run", side_effect=run), patch("builtins.print"):
            self.assertEqual(module.bootstrap(self.args("--model", "openai.gpt-6-luna")), 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0:3], ["aws", "sts", "get-caller-identity"])
        self.assertIn("src.admin.persona_models.bootstrap_defaults", calls[1])
        self.assertEqual(calls[1][-2:], ["--model", "openai.gpt-6-luna"])

    def test_wrong_target_stops_before_kubectl(self):
        with patch.object(
            module.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps({"Account": "222222222222", "Arn": "other"}), "")
        ) as run:
            with self.assertRaisesRegex(ValueError, "installer_target_mismatch"):
                module.bootstrap(self.args())
            self.assertEqual(run.call_count, 1)

    def test_preserved_clear_does_not_claim_configured(self):
        responses = [
            subprocess.CompletedProcess([], 0, json.dumps({"Account": "111111111111", "Arn": "operator"}), ""),
            subprocess.CompletedProcess([], 1, json.dumps({"status": "preserved", "configured": False}), "private diagnostic"),
        ]
        with patch.object(module.subprocess, "run", side_effect=responses), patch("builtins.print") as output:
            self.assertEqual(module.bootstrap(self.args()), 1)
            self.assertNotIn("private diagnostic", str(output.call_args_list))


if __name__ == "__main__":
    unittest.main()
