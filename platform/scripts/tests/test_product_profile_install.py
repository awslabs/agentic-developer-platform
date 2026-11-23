"""Offline Product install/adoption, recovery and admission-contract tests."""

import argparse
import copy
import hashlib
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
import product_profile_inputs as inputs


def load(name, relative):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


state = load("product_upgrade_state", "platform/scripts/upgrade-state.py")
activation = load("product_activation", "platform/scripts/activate-product-profile.py")
release = load("product_release", "platform/scripts/upgrade-github-release.py")
evidence = load("product_release_evidence", "modules/gateway/scripts/deployment-release-evidence.py")


class InputTests(unittest.TestCase):
    def test_fresh_default_and_explicit_choice(self):
        self.assertIs(inputs.choose("", None, {}), False)
        self.assertIs(inputs.choose("on", None, {}), True)
        self.assertIs(inputs.choose("off", True, {}), False)
        self.assertIs(inputs.choose("", None, {inputs.INPUT: True}), True)

    def test_live_legacy_mode_precedes_defaults_and_retained_output(self):
        for live in (False, True):
            self.assertIs(inputs.choose("", live, {inputs.INPUT: not live}, update=True), live)
            name = "/adp/dev/gateway/product-profile-enabled"
            document = {"Parameters": [{"Name": name, "Type": "String", "Value": str(live).lower()}]}
            self.assertIs(inputs.live_setting(document, name), live)

    def test_state_selection_survives_source_and_portable_upgrades(self):
        for portable in ("false", "true"):
            for enabled in (False, True):
                with self.subTest(portable=portable, enabled=enabled), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=portable):
                    fixture = {"outputs": {"release_configuration": {"value": {inputs.INPUT: enabled}}}}
                    self.assertIs(state.release_settings(fixture, "gateway")[inputs.INPUT], enabled)
                    fixture["resources"] = [{"mode": "managed", "type": "aws_ssm_parameter", "name": inputs.INPUT,
                                             "instances": [{"attributes": {"value": str(not enabled).lower()}}]}]
                    self.assertIs(state.release_settings(fixture, "gateway")[inputs.INPUT], not enabled)

    def test_ambiguous_or_malformed_live_values_fail_closed(self):
        name = "/adp/dev/gateway/product-profile-enabled"
        self.assertIsNone(inputs.live_setting({"InvalidParameters": [name]}, name))
        for value in (None, "TRUE", "1", True, " true "):
            with self.subTest(value=value), self.assertRaises(ValueError):
                inputs.live_setting({"Parameters": [{"Name": name, "Type": "String", "Value": value}]}, name)
        for document in ({}, {"InvalidParameters": ["foreign"]}, {"Parameters": [{"Name": name, "Type": "SecureString", "Value": "true"}]}):
            with self.assertRaises(ValueError):
                inputs.live_setting(document, name)

    def test_read_failure_is_not_a_missing_parameter(self):
        with patch.object(inputs.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "AccessDenied")):
            with self.assertRaisesRegex(ValueError, "Cannot read"):
                inputs.read_live("us-east-1", "dev")

    def test_workflow_retains_only_exact_owned_parameter(self):
        fixture = {"format_version": "1.0", "values": {"outputs": {}, "root_module": {"resources": [
            {"mode": "managed", "address": "aws_ssm_parameter.product_profile_enabled", "values": {"value": "true"}},
            {"mode": "managed", "address": "module.foreign.aws_ssm_parameter.product_profile_enabled", "values": {"value": "false"}},
        ]}}}
        self.assertEqual(inputs.retained_settings(inputs.from_show(fixture)), {inputs.INPUT: True})
        self.assertEqual(inputs.from_show({"format_version": "1.0"}), {})

    def test_exact_existing_parameter_is_imported_without_writing_live_ssm(self):
        source = (ROOT / "platform/scripts/deploy-all.sh").read_text()
        helper = source[source.index("tf_adopt_existing() {"):source.index("# Helper: run the gateway schema migration")]
        for tracked, present, expected in ((False, True, 1), (True, True, 0), (False, False, 0)):
            with self.subTest(tracked=tracked, present=present), tempfile.TemporaryDirectory() as temporary:
                capture = Path(temporary) / "imports"
                script = helper + '''
terraform() {
  if [ "$1 $2" = "state show" ]; then return "$TRACKED"; fi
  [ "$1" = import ] || exit 80
  printf '%s\\n' "$*" >> "$CAPTURE"
}
probe() { return "$PRESENT"; }
warn() { exit 81; }
tf_adopt_existing aws_ssm_parameter.product_profile_enabled /adp/dev/gateway/product-profile-enabled probe -- -var product_profile_enabled=true
'''
                result = subprocess.run(["bash", "-c", script], text=True, capture_output=True,
                                        env=dict(os.environ, CAPTURE=str(capture), TRACKED=str(0 if tracked else 1), PRESENT=str(0 if present else 1)))
                self.assertEqual(result.returncode, 0, result.stderr)
                lines = capture.read_text().splitlines() if capture.exists() else []
                self.assertEqual(len(lines), expected)
                if lines:
                    self.assertIn("-var product_profile_enabled=true aws_ssm_parameter.product_profile_enabled /adp/dev/gateway/product-profile-enabled", lines[0])

    def test_real_default_receipt_resumes_after_parameter_materializes(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            config = directory / "gateway.tfvars"
            config.write_text("cost_center = \"test\"\n")
            args = argparse.Namespace(account="123456789012", region="us-east-1", environment="dev", mode="",
                                      receipt=directory / "receipt.json", preserved=None, resume=False, var_file=config)
            name = "/adp/dev/gateway/product-profile-enabled"
            self.assertEqual(inputs.prepare(args, read=lambda: {"InvalidParameters": [name]}), "false")
            args.resume = True
            live = {"Parameters": [{"Name": name, "Type": "String", "Value": "false"}]}
            self.assertEqual(inputs.prepare(args, read=lambda: live), "false")
            live["Parameters"][0]["Value"] = "true"
            with self.assertRaisesRegex(ValueError, "changed during"):
                inputs.prepare(args, read=lambda: live)

    def test_source_configuration_and_legacy_adoption_are_bound_before_apply(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            config = directory / "gateway.tfvars"
            for value in ("true # selected by operator", "true#comment", "true//comment"):
                config.write_text(f"product_profile_enabled = {value}\n")
                self.assertIs(inputs.configuration(config)[inputs.INPUT], True)
            args = argparse.Namespace(account="123456789012", region="us-east-1", environment="dev", mode="",
                                      receipt=directory / "receipt.json", preserved=None, resume=False, var_file=config)
            name = "/adp/dev/gateway/product-profile-enabled"
            live = {"Parameters": [{"Name": name, "Type": "String", "Value": "false"}]}
            self.assertEqual(inputs.prepare(args, read=lambda: live), "false")
            config.write_text("product_profile_enabled = var.unreviewed\n")
            with self.assertRaises(ValueError):
                inputs.configuration(config)

    def test_receipt_boolean_is_not_an_integer(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            config = path / "gateway.tfvars"
            config.write_text("")
            args = argparse.Namespace(account="123456789012", region="us-east-1", environment="dev", mode="",
                                      receipt=path / "receipt.json", preserved=None, resume=False, var_file=config)
            read = lambda: {"InvalidParameters": ["/adp/dev/gateway/product-profile-enabled"]}
            inputs.prepare(args, read=read)
            document = json.loads(args.receipt.read_text())
            document["selected"] = 0
            args.receipt.write_text(json.dumps(document))
            args.resume = True
            with self.assertRaises(ValueError):
                inputs.prepare(args, read=read)

    def test_native_and_release_cli_reject_invalid_mode_without_cloud_calls(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            aws = path / "aws"
            aws.write_text('#!/bin/sh\ntouch "$AWS_UNEXPECTED"\nexit 99\n')
            aws.chmod(0o755)
            env = dict(os.environ, PATH=str(path) + os.pathsep + os.environ["PATH"],
                       ADP_ACCOUNT_ID="123456789012", ADP_REGION="us-east-1", ADP_ENVIRONMENT="dev",
                       ADP_GITHUB_ORG="example", AWS_UNEXPECTED=str(path / "unexpected"))
            for command in (["bash", "deploy.sh"], ["bash", "platform/scripts/deploy-all.sh"],
                            [sys.executable, "platform/scripts/upgrade-github-release.py", "--release", "v1.2.0"]):
                result = subprocess.run([*command, "--product-profile", "invalid"], cwd=ROOT,
                                        env=env, text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("product-profile", result.stderr + result.stdout)
            self.assertFalse((path / "unexpected").exists())

    def test_each_gateway_plan_keeps_the_explicit_mode_after_preserved_inputs(self):
        source = ROOT / "platform/scripts/terraform-update.sh"
        for module in ("gateway", "gateway-alb-wire", "gateway-final", "gateway-worker-authority"):
            script = f'''set -e
source "{source}"
terraform() {{
  if [ "$1" = plan ]; then printf '%s\\n' "$*" > "$CAPTURE"; return 0; fi
}}
fail() {{ echo "$*" >&2; exit 1; }}
ok() {{ :; }}
PRODUCT_PROFILE_MODE=on
terraform_update_apply {module} original.tfvars -var product_profile_enabled=false
'''
            with tempfile.TemporaryDirectory() as temporary:
                capture = Path(temporary) / "args"
                result = subprocess.run(["bash", "-c", script], env=dict(os.environ, CAPTURE=str(capture)), text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                arguments = capture.read_text()
                self.assertGreater(arguments.index("product_profile_enabled=true"), arguments.index("product_profile_enabled=false"))


class ActivationTests(unittest.TestCase):
    def scenario(self, directory, *, enabled=True, onboarding=False, selected_onboarding=None):
        args = argparse.Namespace(account="123456789012", region="us-east-1", environment="dev", source="a" * 40,
                                  image="123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@sha256:" + "b" * 64,
                                  root=ROOT, checkpoint=directory / "checkpoint.json")
        binding = {key: getattr(args, key) for key in ("account", "region", "environment", "source")}
        args.checkpoint.write_text(json.dumps({"binding": binding, "phases": {"gateway": "complete", "frontend": "complete"}}))
        Path(str(args.checkpoint) + ".product-profile.json").write_text(json.dumps({"selected": enabled}))
        if selected_onboarding is not None:
            args.require_onboarding_selection = True
            Path(str(args.checkpoint) + ".product-onboarding.json").write_text(json.dumps({
                "selected": selected_onboarding,
                "binding": {**{key: getattr(args, key) for key in ("account", "region", "environment")},
                            "product_profile_selected": str(enabled).lower()},
            }))
        deployment = {"kind": "Deployment", "metadata": {"name": "bedrockgateway", "namespace": "adp-gateway", "uid": "owned", "resourceVersion": "1", "generation": 1},
                      "spec": {"replicas": 1, "template": {"spec": {"containers": [{"name": "bedrockgateway", "image": args.image,
                               "env": [{"name": activation.FLAG, "value": "false"}, {"name": "BG_PRODUCT_ONBOARDING_ENABLED", "value": str(onboarding).lower()}, {"name": "OTHER", "value": "preserved"}]}]}}},
                      "status": {"observedGeneration": 1, "updatedReplicas": 1, "readyReplicas": 1, "replicas": 1}}
        head = evidence.migration_head(ROOT / "modules/gateway/alembic/versions")
        proof = {"source_revision": args.source, "database_heads": [head], "image_heads": [head],
                 "cli_manifest_sha256": hashlib.sha256((ROOT / "modules/gateway/cli/command-manifest.json").read_bytes()).hexdigest(),
                 "product_profile_enabled": "false", "product_onboarding_enabled": str(onboarding).lower()}
        calls = []
        def run(argv, **kwargs):
            calls.append(argv)
            if argv[:3] == ["aws", "ssm", "get-parameters"]:
                name = argv[argv.index("--names") + 1]
                value = selected_onboarding if name.endswith("product-onboarding-enabled") else enabled
                return json.dumps({"Parameters": [{"Name": name, "Type": "String", "Value": str(value).lower()}]})
            if argv[:3] == ["aws", "ssm", "get-parameter"]:
                return json.dumps({"Parameter": {"Value": "example.cloudfront.net"}})
            if "exec" in argv:
                return json.dumps(proof)
            if "patch" in argv:
                operations = json.loads(argv[-1])
                desired = {activation.FLAG: str(enabled).lower(), activation.ONBOARDING_FLAG: str(onboarding if selected_onboarding is None else selected_onboarding).lower()}
                self.assertEqual(operations, activation.activation_patch(deployment, desired))
                for operation in operations:
                    if operation["op"] == "replace":
                        index = int(operation["path"].split("/")[-2])
                        deployment["spec"]["template"]["spec"]["containers"][0]["env"][index]["value"] = operation["value"]
            return ""
        def get(*argv):
            if "pods" in argv:
                return {"items": [{"metadata": {"name": "selected-pod"}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]}
            return copy.deepcopy(deployment)
        return args, deployment, proof, calls, run, get

    def activate(self, args, run, get, *, served=b"matching"):
        assets = {"https://example.cloudfront.net/": hashlib.sha256(b"matching").hexdigest()}
        original = activation.verify_clients
        with patch.object(activation, "client_assets", return_value=assets), \
             patch.object(activation, "verify_clients", side_effect=lambda assets, read: original(assets, read=read, deadline_seconds=0)):
            return activation.activate(args, run=run, get=get, read=lambda url: served)

    def test_enablement_follows_all_observations_and_preserves_other_gates(self):
        for onboarding in (False, True):
            with tempfile.TemporaryDirectory() as temporary:
                args, deployment, proof, calls, run, get = self.scenario(Path(temporary), onboarding=onboarding)
                result = self.activate(args, run, get)
                self.assertIs(result["product_profile_enabled"], True)
                self.assertIs(result["product_onboarding_enabled"], onboarding)
                self.assertEqual(sum("patch" in call for call in calls), 1)
                self.assertLess(next(i for i,c in enumerate(calls) if "exec" in c), next(i for i,c in enumerate(calls) if "patch" in c))
                self.assertEqual(deployment["spec"]["template"]["spec"]["containers"][0]["env"][-1], {"name": "OTHER", "value": "preserved"})

    def test_mismatched_schema_image_cli_or_clients_cannot_open_admission(self):
        for field in ("database_heads", "image_heads", "source_revision", "cli_manifest_sha256", "clients"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as temporary:
                args, deployment, proof, calls, run, get = self.scenario(Path(temporary))
                if field != "clients":
                    proof[field] = "wrong"
                with self.assertRaises(ValueError):
                    self.activate(args, run, get, served=b"wrong" if field == "clients" else b"matching")
                self.assertFalse(any("patch" in call for call in calls))

    def test_incomplete_frontend_checkpoint_cannot_open_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, deployment, proof, calls, run, get = self.scenario(Path(temporary))
            checkpoint = json.loads(args.checkpoint.read_text())
            checkpoint["phases"]["frontend"] = "pending"
            args.checkpoint.write_text(json.dumps(checkpoint))
            with self.assertRaisesRegex(ValueError, "completed Gateway and frontend"):
                self.activate(args, run, get)
            self.assertFalse(any("patch" in call for call in calls))

    def test_default_off_does_not_probe_clients_or_mutate_runtime(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, deployment, proof, calls, run, get = self.scenario(Path(temporary), enabled=False)
            result = self.activate(args, run, get)
            self.assertIs(result["product_profile_enabled"], False)
            self.assertFalse(any("patch" in call or "exec" in call for call in calls))

    def test_unknown_patch_outcome_stops_and_resume_reads_back_without_repatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, deployment, proof, calls, run, get = self.scenario(Path(temporary))
            def unknown(argv, **kwargs):
                result = run(argv, **kwargs)
                if "patch" in argv:
                    raise subprocess.TimeoutExpired(argv, 60)
                return result
            with self.assertRaises(subprocess.TimeoutExpired):
                self.activate(args, unknown, get)
            self.assertEqual(sum("patch" in call for call in calls), 1)
            proof["product_profile_enabled"] = "true"
            self.activate(args, run, get)
            self.assertEqual(sum("patch" in call for call in calls), 1)

    def test_canonical_activation_opens_both_selected_flags_atomically(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, deployment, proof, calls, run, get = self.scenario(Path(temporary), selected_onboarding=True)
            result = self.activate(args, run, get)
            self.assertTrue(result["product_onboarding_enabled"])
            patches = [json.loads(call[-1]) for call in calls if "patch" in call]
            self.assertEqual(len(patches), 1)
            self.assertEqual([item["op"] for item in patches[0]], ["test", "test", "replace", "replace"])
            self.assertEqual(activation.flags(activation.container(deployment)), {activation.FLAG: "true", activation.ONBOARDING_FLAG: "true"})

    def test_canonical_onboarding_selection_is_required_and_bound(self):
        for failure in ("absent", "wrong-target", "wrong-profile", "changed-selection", "profile-disabled"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                args, deployment, proof, calls, run, get = self.scenario(
                    Path(temporary), enabled=failure != "profile-disabled", selected_onboarding=True)
                path = Path(str(args.checkpoint) + ".product-onboarding.json")
                selection = json.loads(path.read_text())
                if failure == "absent":
                    path.unlink()
                else:
                    if failure == "wrong-target":
                        selection["binding"]["account"] = "000000000000"
                    if failure == "wrong-profile":
                        selection["binding"]["product_profile_selected"] = "false"
                    if failure == "changed-selection":
                        selection["selected"] = False
                    path.write_text(json.dumps(selection))
                with self.assertRaises(ValueError):
                    self.activate(args, run, get)
                self.assertFalse(any("patch" in call for call in calls))

    def test_disabled_onboarding_is_preserved_with_profiles_enabled(self):
        with tempfile.TemporaryDirectory() as temporary:
            args, deployment, proof, calls, run, get = self.scenario(Path(temporary), selected_onboarding=False)
            result = self.activate(args, run, get)
            self.assertFalse(result["product_onboarding_enabled"])
            self.assertEqual(activation.flags(activation.container(deployment)), {activation.FLAG: "true", activation.ONBOARDING_FLAG: "false"})


if __name__ == "__main__":
    unittest.main()
