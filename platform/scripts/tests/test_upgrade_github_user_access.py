"""Preserve personal GitHub access through source, release and owner updates."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("github_access_upgrade", ROOT / "platform/scripts/upgrade-state.py")
state = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(state)
INPUT = "github_user_access_enabled"


def parameter(enabled=True, **attributes):
    return {"mode": "managed", "type": "aws_ssm_parameter", "name": INPUT,
            "instances": [{"attributes": {"name": "/adp/test/gateway/github-user-access-enabled",
                "type": "String", "value": str(enabled).lower(), **attributes}}]}


def shown(enabled):
    return {"format_version": "1.0", "values": {"outputs": {
        "unrelated_secret": {"sensitive": True, "value": "must-not-be-printed"}},
        "root_module": {"resources": [{"address": "aws_ssm_parameter." + INPUT,
            "mode": "managed", "type": "aws_ssm_parameter", "values": parameter(enabled)["instances"][0]["attributes"]}]}}}


class GitHubUserAccessRetentionTests(unittest.TestCase):
    def test_both_choices_survive_historical_output_omission_and_stale_outputs(self):
        for mode in ("false", "true"):
            for enabled in (False, True):
                # Covers the observed old release (no output), and targeted
                # parameter updates whose old root output still says the opposite.
                for saved in ({}, {INPUT: not enabled}):
                    with self.subTest(mode=mode, enabled=enabled, saved=saved), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=mode):
                        fixture = {"resources": [parameter(enabled)], "outputs": {"release_configuration": {"value": saved}}}
                        self.assertIs(state.release_settings(fixture, "gateway")[INPUT], enabled)

    def test_future_recorded_boolean_survives_both_upgrade_modes(self):
        for mode in ("false", "true"):
            for enabled in (False, True):
                with self.subTest(mode=mode, enabled=enabled), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=mode):
                    fixture = {"outputs": {"release_configuration": {"value": {INPUT: enabled}}}}
                    self.assertIs(state.release_settings(fixture, "gateway")[INPUT], enabled)

    def test_absent_or_unrelated_parameter_does_not_select_access(self):
        unrelated, data = parameter(), parameter()
        unrelated["module"] = "module.other"
        data["mode"] = "data"
        for mode in ("false", "true"):
            for fixture in ({}, {"resources": [unrelated, data]}):
                with self.subTest(mode=mode, fixture=fixture), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=mode):
                    self.assertNotIn(INPUT, state.release_settings(fixture, "gateway"))

    def test_malformed_or_ambiguous_owner_is_not_coerced(self):
        empty, indexed, deposed = parameter(), parameter(), parameter()
        empty["instances"] = []
        indexed["instances"][0]["index_key"] = 0
        deposed["instances"][0]["deposed"] = "deadbeef"
        bad_resources = ([parameter(value="TRUE")], [parameter(value=False)],
                         [parameter(type="SecureString")], [parameter(name="/unrelated/flag")],
                         [parameter(name=None)], [parameter(), parameter(False)],
                         [empty], [empty, parameter()], [indexed], [deposed])
        for mode in ("false", "true"):
            for resources in bad_resources:
                with self.subTest(mode=mode, resources=resources), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=mode):
                    with self.assertRaisesRegex(ValueError, "personal GitHub access"):
                        state.release_settings({"resources": resources}, "gateway")
            for value in ("true", "false", 0, 1, None):
                with self.subTest(mode=mode, saved=value), patch.dict(os.environ, ADP_PORTABLE_RELEASE_CONFIG=mode):
                    with self.assertRaisesRegex(ValueError, "personal GitHub access"):
                        state.release_settings({"outputs": {"release_configuration": {"value": {INPUT: value}}}}, "gateway")

    def reader(self, document):
        return subprocess.run([sys.executable, str(ROOT / "platform/scripts/github_user_access_inputs.py")],
                              input=json.dumps(document), capture_output=True, text=True)

    def test_workflow_reader_returns_only_owned_choice(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                result = self.reader(shown(enabled))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {INPUT: enabled})
                self.assertNotIn("must-not-be-printed", result.stdout + result.stderr)
        empty = self.reader({"format_version": "1.0"})
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertEqual(json.loads(empty.stdout), {})
        recorded = self.reader({"format_version": "1.0", "values": {"outputs": {
            "release_configuration": {"value": {INPUT: False}}}}})
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertEqual(json.loads(recorded.stdout), {INPUT: False})

    def test_workflow_reader_does_not_read_other_owners_or_print_invalid_state(self):
        nested = shown(True)
        nested["values"]["root_module"] = {"child_modules": [{"address": "module.other", "resources": [
            {**shown(True)["values"]["root_module"]["resources"][0], "address": "module.other.aws_ssm_parameter." + INPUT}]}]}
        result = self.reader(nested)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {})
        invalid = copy.deepcopy(shown(True))
        invalid["values"]["root_module"]["resources"][0]["values"]["value"] = "must-not-be-printed"
        wrong_mode, wrong_type, duplicate = shown(True), shown(True), shown(True)
        wrong_mode["values"]["root_module"]["resources"][0]["mode"] = "data"
        wrong_type["values"]["root_module"]["resources"][0]["type"] = "aws_other_resource"
        duplicate["values"]["root_module"]["resources"] *= 2
        for document in ({}, [], {"format_version": "future"}, {"format_version": "1.0", "planned_values": {}},
                         invalid, wrong_mode, wrong_type, duplicate):
            with self.subTest(document=document):
                result = self.reader(document)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("must-not-be-printed", result.stderr)

    def test_real_workflow_steps_keep_overlay_private_and_stop_on_state_failure(self):
        for name, plans in (("gateway-infra-plan.yml", 1), ("gateway-infra-apply.yml", 2)):
            content = (ROOT / ".github/workflows" / name).read_text()
            step = content.split("      - name: Retain personal GitHub access input\n", 1)[1].split("\n      - name:", 1)[0]
            script = textwrap.dedent(step.split("        run: |\n", 1)[1])
            prefix = 'terraform() { [ "$STATE_READ_FAIL" = false ] || return 1; printf "%s\\n" "$OWNER_STATE"; }\n'
            self.assertEqual(content.count('-var-file="$ADP_GITHUB_USER_ACCESS_INPUTS"'), plans)
            for enabled in (False, True):
                for fail in (False, True):
                    with self.subTest(workflow=name, enabled=enabled, fail=fail), tempfile.TemporaryDirectory() as temporary:
                        journal = Path(temporary) / "environment"
                        environment = dict(os.environ, RUNNER_TEMP=temporary, GITHUB_ENV=str(journal),
                                           OWNER_STATE=json.dumps(shown(enabled)), STATE_READ_FAIL=str(fail).lower())
                        result = subprocess.run(["bash", "-c", prefix + script], cwd=ROOT / "modules/gateway/infra",
                                                env=environment, capture_output=True, text=True)
                        self.assertEqual(result.returncode == 0, not fail, result.stderr)
                        self.assertNotIn("must-not-be-printed", result.stdout + result.stderr)
                        self.assertEqual(journal.exists(), not fail)
                        if not fail:
                            overlay = Path(journal.read_text().strip().split("=", 1)[1])
                            self.assertEqual(json.loads(overlay.read_text()), {INPUT: enabled})
                            self.assertEqual(overlay.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
