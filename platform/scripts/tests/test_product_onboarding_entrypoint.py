"""Exercise onboarding selection through the real release and shell entrypoints."""
import argparse
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("onboarding_release", ROOT / "platform/scripts/upgrade-github-release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class OnboardingEntrypointTests(unittest.TestCase):
    def test_invalid_and_conflicting_choices_do_not_reach_aws(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            aws = path / "aws"
            aws.write_text('#!/bin/sh\ntouch "$UNEXPECTED_AWS"\nexit 99\n')
            aws.chmod(0o755)
            env = dict(os.environ, PATH=str(path) + os.pathsep + os.environ["PATH"],
                       ADP_ACCOUNT_ID="123456789012", ADP_REGION="us-east-1", ADP_ENVIRONMENT="dev",
                       ADP_GITHUB_ORG="example", ADP_GITLAB="", UNEXPECTED_AWS=str(path / "called"))
            for executable in ("deploy.sh", "platform/scripts/deploy-all.sh"):
                for args in (("--product-onboarding", "invalid"),
                             ("--product-onboarding", "on", "--product-profile", "off"),
                             ("--update", "--gitlab-only", "--product-onboarding", "on")):
                    with self.subTest(executable=executable, args=args):
                        result = subprocess.run(["bash", str(ROOT / executable), *args], env=env, capture_output=True, text=True)
                        self.assertNotEqual(result.returncode, 0)
            self.assertFalse((path / "called").exists())

    def test_release_forwards_both_choices_and_refuses_conflicts_before_resolution(self):
        default = dict(release="v1.2.0", env="dev", region="us-east-1", update=True,
                       local=False, gateway_only=False, dry_run=True)
        for mode in ("on", "off"):
            with patch.object(release, "resolve", return_value=({"id": 1}, "a" * 40)), \
                 patch.object(release, "run", return_value=json.dumps({"Account": "123456789012", "Arn": "caller"})), \
                 patch.object(release.subprocess, "run") as deploy, contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(release.upgrade(argparse.Namespace(**default, product_onboarding=mode)), 0)
                self.assertIn("--product-onboarding " + mode, out.getvalue())
                deploy.assert_not_called()
        with patch.object(release, "resolve") as resolve:
            with self.assertRaisesRegex(ValueError, "conflicts"):
                release.upgrade(argparse.Namespace(**default, product_onboarding="on", product_profile="off"))
            resolve.assert_not_called()

    def test_all_gateway_passes_keep_requested_mode_after_retained_inputs(self):
        for module in ("gateway", "gateway-alb-wire", "gateway-final", "gateway-worker-authority"):
            for mode in ("on", "off"):
                with self.subTest(module=module, mode=mode), tempfile.TemporaryDirectory() as temporary:
                    path = Path(temporary)
                    (path / "integration-before.json").write_text('{"account":"123456789012"}')
                    (path / "gateway.tfvars.json").write_text(json.dumps({"product_onboarding_enabled": mode == "off"}))
                    script = '''set -euo pipefail
source "$HELPER"
terraform() { python3 -c 'import json,os,sys; open(os.environ["CAPTURE"],"w").write(json.dumps(sys.argv[1:]))' "$@"; }
ok() { :; }
fail() { echo "$*" >&2; exit 1; }
terraform_update_apply "$MODULE" "$UPGRADE_RUN_DIR/gateway.tfvars.json"
'''
                    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=dict(
                        os.environ, HELPER=str(ROOT / "platform/scripts/terraform-update.sh"),
                        UPGRADE_RUN_DIR=str(path), ACCOUNT_ID="123456789012", MODULE=module,
                        PRODUCT_ONBOARDING_MODE=mode, CAPTURE=str(path / "args.json")))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    args = json.loads((path / "args.json").read_text())
                    selection = "product_onboarding_enabled=" + str(mode == "on").lower()
                    self.assertIn(selection, args)
                    self.assertGreater(args.index(selection), max(i for i, arg in enumerate(args) if arg.startswith("-var-file=")))


if __name__ == "__main__":
    unittest.main()
