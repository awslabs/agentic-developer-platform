"""Optional GitLab selection and canonical scope tests; no cloud mutations."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "platform/scripts"))
import gitlab_inputs as inputs


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "platform/scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = load("gitlab_release", "upgrade-github-release.py")
checkpoints = load("gitlab_checkpoints", "deploy-checkpoints.py")


class SelectionTests(unittest.TestCase):
    def test_fresh_default_and_explicit_selection_do_not_read_aws(self):
        read = Mock(side_effect=AssertionError("unexpected discovery"))
        self.assertEqual(inputs.choose("", read=read), "off")
        for mode in ("on", "off"):
            self.assertEqual(inputs.choose(mode, update=True, read=read), mode)
        read.assert_not_called()

    def test_omitted_update_retains_installed_selection(self):
        for installed, selected in ((True, "on"), (False, "off")):
            self.assertEqual(inputs.choose("", update=True, read=lambda: installed), selected)

    def test_fresh_gitlab_selects_product_dependency_without_reading_aws(self):
        read = Mock(side_effect=AssertionError("unexpected discovery"))
        self.assertEqual(inputs.product_dependency("on", "", read=read), "on")
        self.assertEqual(inputs.product_dependency("on", "on", read=read), "on")
        self.assertEqual(inputs.product_dependency("off", "", read=read), "")
        with self.assertRaisesRegex(ValueError, "conflicts"):
            inputs.product_dependency("on", "off", read=read)
        read.assert_not_called()

    def test_update_retains_product_selection_or_requires_explicit_activation(self):
        self.assertEqual(inputs.product_dependency("on", "", update=True, read=lambda: True), "")
        self.assertEqual(inputs.product_dependency("on", "on", update=True, read=lambda: False), "on")
        for value in (False, None, "true", 1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "full --update --product-profile on"):
                inputs.product_dependency("on", "", update=True, read=lambda: value)

    def test_legacy_url_and_new_enabled_marker(self):
        enabled, url = "/adp/dev/gitlab/enabled", "/adp/dev/gitlab/url"
        self.assertFalse(inputs.installed({"InvalidParameters": [enabled, url]}, "dev"))
        self.assertTrue(inputs.installed({"Parameters": [{"Name": url, "Type": "String", "Value": "https://gitlab.example/gitlab"}], "InvalidParameters": [enabled]}, "dev"))
        for value in ("true", "false"):
            self.assertEqual(inputs.installed({"Parameters": [{"Name": enabled, "Type": "String", "Value": value}], "InvalidParameters": [url]}, "dev"), value == "true")

    def test_denial_or_incomplete_response_is_never_absence(self):
        with patch.object(inputs.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "AccessDenied")):
            with self.assertRaisesRegex(ValueError, "Cannot read"):
                inputs.read_installed("us-east-1", "dev")
        for document in ({}, {"InvalidParameters": ["foreign"]}, {"Parameters": [{"Name": "/adp/dev/gitlab/enabled", "Type": "String", "Value": "TRUE"}], "InvalidParameters": ["/adp/dev/gitlab/url"]}):
            with self.subTest(document=document), self.assertRaises(ValueError):
                inputs.installed(document, "dev")

    def test_release_scope_rejects_conflicts_before_resolution(self):
        defaults = dict(release="v1.2.3", env="dev", region="us-east-1", update=True,
                        local=False, gateway_only=False, dry_run=False, gitlab_only=True)
        for change in ({"update": False}, {"gateway_only": True}, {"agent_factory_only": True},
                       {"dev_box_only": True}, {"gitlab": "off"}, {"local": True},
                       {"confirm_destructive": True}, {"reuse_images_from": "other"},
                       {"chat": "retire"}, {"dev_box": "off"}, {"product_profile": "on"},
                       {"gitlab_only": False, "gitlab_plan_only": True}):
            with self.subTest(change=change), patch.object(release, "resolve") as resolve:
                with self.assertRaises(ValueError):
                    release.upgrade(argparse.Namespace(**(defaults | change)))
                resolve.assert_not_called()


class CanonicalScopeTests(unittest.TestCase):
    def fixture(self, directory):
        scripts = directory / "platform/scripts"
        scripts.mkdir(parents=True)
        for name in ("deploy-all.sh", "deploy-prerequisites.sh", "gateway-rollout.sh"):
            shutil.copy(ROOT / "platform/scripts" / name, scripts / name)
        (scripts / "load-deploy-config.sh").write_text(
            'ADP_ACCOUNT_ID=123456789012\nADP_REGION=us-east-1\nADP_ENVIRONMENT=dev\nADP_GITHUB_ORG=example\n')
        (scripts / "upgrade-state.py").write_text('''import json, os, pathlib, sys
with open(os.environ['EVENTS'], 'a') as f: f.write(json.dumps(['state', *sys.argv[1:]]) + '\\n')
if sys.argv[1] == 'prepare':
    directory = pathlib.Path(sys.argv[sys.argv.index('--directory') + 1])
    directory.mkdir(parents=True)
    (directory / 'gateway.tfvars.json').write_text('{"retained_customer_setting": true}')
''')
        driver = directory / "modules/source-control/gitlab/scripts/deploy-gitlab.py"
        driver.parent.mkdir(parents=True)
        driver.write_text('''import json, os, pathlib, sys
with open(os.environ['EVENTS'], 'a') as f:
    f.write(json.dumps(['validate' if '--validate-config' in sys.argv else 'gitlab', *sys.argv[1:]]) + '\\n')
if '--validate-config' in sys.argv:
    raise SystemExit(int(os.environ.get('STATIC_EXIT', '0')))
else:
    assert json.loads(pathlib.Path(os.environ['ADP_GATEWAY_UPDATE_TFVARS']).read_text()) == {'retained_customer_setting': True}
    raise SystemExit(int(os.environ.get('DRIVER_EXIT', '0')))
''')
        binaries = directory / "bin"
        binaries.mkdir()
        aws = binaries / "aws"
        aws.write_text('''#!/usr/bin/env python3
import json, os, sys
with open(os.environ['EVENTS'], 'a') as f: f.write(json.dumps(['aws', *sys.argv[1:]]) + '\\n')
assert sys.argv[1:3] == ['sts', 'get-caller-identity'], sys.argv
print(os.environ.get('CALLER_ACCOUNT', '123456789012'))
''')
        aws.chmod(0o755)
        env = dict(os.environ, PATH=str(binaries) + os.pathsep + os.environ["PATH"],
                   EVENTS=str(directory / "events"), TMPDIR=str(directory), ADP_GITLAB="")
        return scripts / "deploy-all.sh", env

    def run_case(self, options=(), **overrides):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            script, env = self.fixture(directory)
            env.update(overrides)
            result = subprocess.run(["bash", str(script), "--update", "--gitlab-only", *options],
                                    env=env, text=True, capture_output=True)
            path = directory / "events"
            events = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
            return result, events

    def test_plan_only_prepares_original_inputs_and_never_runs_core_or_verify(self):
        result, events = self.run_case(("--gitlab-plan-only",))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([event[0] for event in events], ["validate", "aws", "state", "gitlab"])
        self.assertEqual(events[2][1], "prepare")
        self.assertIn("--plan-only", events[3])
        self.assertIn("no deployment was executed", result.stdout)

    def test_real_scoped_dispatch_requires_preservation_after_module_success(self):
        result, events = self.run_case()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([event[0] for event in events], ["validate", "aws", "state", "gitlab", "state"])
        self.assertEqual(events[-1][1], "verify")
        self.assertNotIn("--plan-only", events[3])

    def test_module_failure_never_reports_success_or_runs_preservation_verification(self):
        result, events = self.run_case(DRIVER_EXIT="19")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([event[0] for event in events], ["validate", "aws", "state", "gitlab"])
        self.assertNotIn("deployment and existing integration preservation verified", result.stdout)

    def test_wrong_identity_blocks_discovery_and_driver(self):
        result, events = self.run_case(CALLER_ACCOUNT="999999999999")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([event[0] for event in events], ["validate", "aws"])

    def test_missing_default_dependencies_stop_before_cloud_discovery(self):
        result, events = self.run_case(STATIC_EXIT="23")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([event[0] for event in events], ["validate"])
        self.assertIn("configuration or installer dependencies", result.stdout)

    def test_conflicting_native_scopes_fail_before_identity(self):
        for options in (("--gitlab", "off"), ("--gateway-only",), ("--agent-factory-only",),
                        ("--dev-box-only",), ("--confirm-destructive",), ("--local",),
                        ("--product-profile", "on"), ("--chat", "retire"), ("--dev-box", "off"), ("--skip-frontend",), ("--from", "gateway")):
            with self.subTest(options=options):
                result, events = self.run_case(options)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(events, [])

    def test_full_install_and_update_resolve_product_dependency_before_checkpoints(self):
        scenarios = [
            (False, [], "false", "on", "NoSuchKey"),
            (False, ["--product-profile", "off"], "false", None, "NoSuchKey"),
            (True, [], "false", None, "NoSuchKey"),
            (True, [], "true", "", "NoSuchKey"),
            (True, ["--product-profile", "on"], "false", "on", "NoSuchKey"),
            (True, [], "true", "", "AccessDenied"),
        ]
        for update, options, live, expected, door_error in scenarios:
            with self.subTest(update=update, options=options, live=live, door_error=door_error), \
                    tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                script, env = self.fixture(directory)
                scripts = script.parent
                for name in ("gitlab_inputs.py", "product_profile_inputs.py", "terraform-update.sh",
                             "upgrade-scope.sh", "gateway-alb-vars.sh"):
                    shutil.copy(ROOT / "platform/scripts" / name, scripts / name)
                (scripts / "preflight-check.sh").write_text("exit 0\n")
                # Run real Door discovery; only its AWS transport is synthetic.
                (scripts / "upgrade-worker-door.py").write_text(f'''import json, os, runpy
from types import SimpleNamespace
from unittest.mock import patch
from botocore.exceptions import ClientError
def get_object(**kwargs):
    with open(os.environ['EVENTS'], 'a') as f: f.write(json.dumps(['door-read', kwargs]) + '\\n')
    raise ClientError({{'Error': {{'Code': os.environ['DOOR_ERROR']}}}}, 'GetObject')
def client(service, **kwargs):
    assert service == 's3'
    return SimpleNamespace(get_object=get_object)
with patch('boto3.Session', return_value=SimpleNamespace(client=client)):
    runpy.run_path({str(ROOT / 'platform/scripts/upgrade-worker-door.py')!r}, run_name='__main__')
''')
                (scripts / "deploy-checkpoints.sh").write_text('''deploy_checkpoint_init() {
  printf '["checkpoint"]\\n' >> "$EVENTS"
  printf '%s' "$PRODUCT_PROFILE_MODE" > "$MODE_CAPTURE"
  exit 43
}
''')
                aws = directory / "bin/aws"
                aws.write_text('''#!/usr/bin/env python3
import json, os, sys
with open(os.environ['EVENTS'], 'a') as f: f.write(json.dumps(['aws', *sys.argv[1:]]) + '\\n')
if sys.argv[1:3] == ['sts', 'get-caller-identity']:
    print('123456789012')
elif sys.argv[1:3] == ['ssm', 'get-parameters']:
    name = sys.argv[sys.argv.index('--names') + 1]
    assert name == '/adp/dev/gateway/product-profile-enabled'
    print(json.dumps({'Parameters': [{'Name': name, 'Type': 'String', 'Value': os.environ['PRODUCT_LIVE']}]}))
else:
    raise SystemExit('unexpected cloud operation')
''')
                capture = directory / "product-mode"
                env.update(MODE_CAPTURE=str(capture), PRODUCT_LIVE=live, DOOR_ERROR=door_error)
                result = subprocess.run(["bash", str(script), "--gitlab", "on", "--dev-box", "off",
                                         *(["--update"] if update else []), *options],
                                        env=env, text=True, capture_output=True)
                event_path = Path(env["EVENTS"])
                events = [json.loads(line) for line in event_path.read_text().splitlines()] if event_path.exists() else []
                door_reads = [event for event in events if event[0] == "door-read"]
                self.assertEqual(door_reads, [["door-read", {
                    "Bucket": "adp-terraform-state-123456789012",
                    "Key": "dev/modules/worker-door/terraform.tfstate",
                    "ExpectedBucketOwner": "123456789012",
                }]] if update and expected is not None else [])
                if expected is None:
                    self.assertFalse(capture.exists(), result.stdout + result.stderr)
                    self.assertIn("Product", result.stdout + result.stderr)
                elif door_error == "AccessDenied":
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertFalse(capture.exists())
                    self.assertIn("GetObject AccessDenied", result.stdout + result.stderr)
                else:
                    self.assertEqual(result.returncode, 43, result.stdout + result.stderr)
                    self.assertEqual(capture.read_text(), expected)
                    self.assertEqual(events[-1], ["checkpoint"])
                    if update:
                        self.assertEqual(events[-2][0], "door-read")

    def test_checkpoint_requires_frontend_and_product_before_gitlab(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "checkpoint.json"
            binding = {"source": "a" * 40}
            checkpoints.initialize(path, binding)
            state = json.loads(path.read_text())
            for phase in checkpoints.PHASES[:checkpoints.PHASES.index("gitlab")]:
                state["phases"][phase] = "complete"
            state["phases"]["frontend"] = "failed"
            path.write_text(json.dumps(state))
            with self.assertRaisesRegex(ValueError, "incomplete prerequisite"):
                checkpoints.initialize(path, binding, resume=True, start="gitlab")
            state["phases"]["frontend"] = "complete"
            path.write_text(json.dumps(state))
            checkpoints.initialize(path, binding, resume=True, start="gitlab")
            self.assertEqual(json.loads(path.read_text())["phases"]["gitlab"], "pending")


if __name__ == "__main__":
    unittest.main()
