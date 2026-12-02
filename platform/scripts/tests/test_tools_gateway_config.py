"""A normal gateway update retains prepared Tools without minting release metadata."""

from copy import deepcopy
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
SPEC = importlib.util.spec_from_file_location("tools_gateway_config", ROOT / "modules/gateway/scripts/tools-gateway-config.py")
config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(config)
ACCOUNT, REGION, ENV = "123456789012", "us-east-1", "dev"
VALUES = {
    "ADP_TOOLS_GATEWAY_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/adp-tools-dev-gateway",
    "ADP_TOOLS_FACADE_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/adp-dev-role-tools-facade",
    "ADP_TOOLS_ASSERTION_KEY_ARN": f"arn:aws:kms:{REGION}:{ACCOUNT}:key/00000000-0000-0000-0000-000000000002",
}
COMPLETE = {**VALUES, "ADP_TOOLS_RECONCILER_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/adp-dev-role-tools-reconciler"}
NAMES = [f"/adp/{ENV}/tools/{suffix}" for suffix in config.PARAMETERS.values()]
MISSING = {"Parameters": [], "InvalidParameters": NAMES}


def obj(kind, name):
    return {"kind": kind, "metadata": {"name": name, "namespace": "adp-gateway", "uid": "original-" + name,
                                      "resourceVersion": "10"}}


def current(values=VALUES):
    return {**obj("ConfigMap", "bedrockgateway-config"), "data": {**values, "UNRELATED": "retained"}}


def deployment(values=VALUES):
    # The first installer commits precisely this canonical JSON, with newline,
    # as its rollout marker. A plain JSON hash without the newline must not match.
    marker = hashlib.sha256((json.dumps(values, sort_keys=True, separators=(",", ":")) + "\n").encode()).hexdigest()
    return {**obj("Deployment", "bedrockgateway"), "spec": {"template": {"metadata": {"annotations": {
        "adp.io/tools-prepared": marker,
    }}}}}


def published(values=VALUES):
    return {"Parameters": [{"Name": name, "Type": "String", "Value": values[key]}
                           for name, key in zip(NAMES, config.PARAMETERS)], "InvalidParameters": []}


class ToolsGatewayConfigTests(unittest.TestCase):
    def resolve(self, responses):
        with patch.object(config, "read_parameters", side_effect=responses[:1]), \
                patch.object(config, "read_command", side_effect=responses[1:]) as reads:
            result = config.resolve(ACCOUNT, REGION, ENV)
        return result, reads.call_args_list

    def test_first_install_without_tools_stays_disabled(self):
        for existing in (None, current({}), current(dict.fromkeys(VALUES, ""))):
            with self.subTest(existing=existing):
                result, reads = self.resolve([MISSING, existing])
                self.assertEqual(result, dict.fromkeys(COMPLETE, ""))
                self.assertEqual(len(reads), 1)

    def test_prepared_runtime_survives_gateway_upgrade_without_ssm_publication(self):
        before = [deepcopy(MISSING), current(), deployment()]
        saved = deepcopy(before)
        result, reads = self.resolve(before)
        self.assertEqual(result, COMPLETE)
        self.assertEqual(before, saved)
        self.assertEqual([call.args[:3] for call in reads], [
            ("kubectl", "get", "configmap"), ("kubectl", "get", "deployment"),
        ])
        self.assertNotIn("put-parameter", repr(reads))

    def test_complete_release_is_canonical_and_does_not_require_prepared_objects(self):
        # Existing qualified releases can use reviewed role paths/names that
        # predate the portable first installer's fixed role naming convention.
        release = {**VALUES, "ADP_TOOLS_GATEWAY_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/tools/qualified-gateway"}
        result, reads = self.resolve([published(release)])
        self.assertEqual(result, {**release, config.RECONCILER: COMPLETE[config.RECONCILER]})
        self.assertEqual(len(reads), 0)

    def test_explicitly_cleared_configuration_does_not_restore_old_marker_values(self):
        for keys in (VALUES, COMPLETE):
            result, reads = self.resolve([MISSING, current(dict.fromkeys(keys, ""))])
            self.assertEqual(result, dict.fromkeys(COMPLETE, ""))
            self.assertEqual(len(reads), 1, "a stale deployment annotation cannot reactivate cleared configuration")

    def test_legacy_and_current_prepared_markers_retain_the_canonical_cleanup_role(self):
        for values, marker_values in ((VALUES, VALUES), (COMPLETE, VALUES), (COMPLETE, COMPLETE)):
            with self.subTest(values=values, marker_values=marker_values):
                result, _ = self.resolve([MISSING, current(values), deployment(marker_values)])
                self.assertEqual(result, COMPLETE)

    def test_enabled_explicitly_cleared_or_foreign_cleanup_role_is_not_legacy_absence(self):
        for role in ("", COMPLETE[config.RECONCILER] + "-foreign", COMPLETE[config.RECONCILER].replace(ACCOUNT, "999999999999")):
            values = {**VALUES, config.RECONCILER: role}
            for marker_values in (VALUES, values, COMPLETE):
                with self.subTest(role=role, marker_values=marker_values), self.assertRaises(ValueError):
                    self.resolve([MISSING, current(values), deployment(marker_values)])
        with self.assertRaises(ValueError):
            self.resolve([MISSING, current(VALUES), deployment(COMPLETE)])

    def test_both_gateway_entrypoints_render_all_four_runtime_values(self):
        for path in (ROOT / "platform/scripts/deploy-all.sh", ROOT / ".github/workflows/gateway-deploy.yml"):
            source = path.read_text()
            binding = next(line.strip() for line in source.splitlines() if line.strip().startswith("read -r ADP_TOOLS_GATEWAY_ROLE_ARN"))
            self.assertEqual(binding, 'read -r ' + ' '.join(config.VARIABLES) + ' <<< "$TOOLS_GATEWAY_VALUES"')
            for name in config.VARIABLES:
                self.assertIn('s|__' + name + '__|${' + name + '}|g', source)
        self.assertIn('ADP_TOOLS_RECONCILER_ROLE_ARN: "__ADP_TOOLS_RECONCILER_ROLE_ARN__"',
                      (ROOT / "modules/gateway/k8s/configmap.yaml").read_text())

    def test_partial_ssm_release_is_not_combined_with_prepared_values(self):
        partial = published()
        partial["Parameters"].pop()
        partial["InvalidParameters"] = [NAMES[-1]]
        with patch.object(config, "read_parameters", return_value=partial) as reads:
            with self.assertRaises(ValueError):
                config.resolve(ACCOUNT, REGION, ENV)
        self.assertEqual(reads.call_count, 1)

    def test_unowned_or_tampered_prepared_values_are_refused(self):
        missing_marker = deployment()
        missing_marker["spec"]["template"]["metadata"]["annotations"] = {}
        wrong_marker = deployment()
        wrong_marker["spec"]["template"]["metadata"]["annotations"][config.PREPARED] = "0" * 64
        wrong_object = deployment()
        wrong_object["metadata"]["namespace"] = "another"
        for existing in (None, missing_marker, wrong_marker, wrong_object):
            with self.subTest(existing=existing), self.assertRaises(ValueError):
                self.resolve([MISSING, current(), existing])

    def test_prepared_role_scope_and_complete_key_set_are_required_even_with_matching_marker(self):
        bad_values = [
            {**VALUES, "ADP_TOOLS_FACADE_ROLE_ARN": ""},
            {**VALUES, "ADP_TOOLS_GATEWAY_ROLE_ARN": f"arn:aws:iam::{ACCOUNT}:role/adp-tools-prod-gateway"},
            {**VALUES, "ADP_TOOLS_GATEWAY_ROLE_ARN": "arn:aws:iam::999999999999:role/adp-tools-dev-gateway"},
            {**VALUES, "ADP_TOOLS_ASSERTION_KEY_ARN": VALUES["ADP_TOOLS_ASSERTION_KEY_ARN"].replace("us-east-1", "us-west-2")},
            {**VALUES, "ADP_TOOLS_ASSERTION_KEY_ARN": f"arn:aws:kms:{REGION}:{ACCOUNT}:alias/tools"},
        ]
        for values in bad_values:
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.resolve([MISSING, current(values), deployment(values)])

    def test_published_foreign_or_malformed_references_are_refused(self):
        for key, value in (("ADP_TOOLS_GATEWAY_ROLE_ARN", "arn:aws:iam::999999999999:role/gateway"),
                           ("ADP_TOOLS_FACADE_ROLE_ARN", "role/name\nOTHER=value"),
                           ("ADP_TOOLS_ASSERTION_KEY_ARN", f"arn:aws:kms:{REGION}:{ACCOUNT}:alias/tools")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.resolve([published({**VALUES, key: value})])

    def test_ssm_inventory_cannot_hide_missing_duplicate_or_unexpected_parameters(self):
        duplicate = published()
        duplicate["Parameters"][-1] = deepcopy(duplicate["Parameters"][0])
        wrong_type = published()
        wrong_type["Parameters"][0]["Type"] = "SecureString"
        for response in ({}, {"Parameters": [], "InvalidParameters": []}, duplicate, wrong_type):
            with self.subTest(response=response), self.assertRaises(ValueError):
                self.resolve([response])

    def test_aws_and_kubernetes_read_failures_are_never_disabled_fallbacks(self):
        for responses in ([ValueError("AWS denied")], [MISSING, ValueError("Kubernetes denied")],
                          [MISSING, current(), ValueError("Kubernetes denied")]):
            with self.subTest(responses=responses), self.assertRaises(ValueError):
                self.resolve(responses)
        with patch.object(config.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "private error")):
            with self.assertRaisesRegex(ValueError, "Cannot read Tools configuration") as result:
                config.read_command("aws", "ssm", "get-parameters")
            self.assertNotIn("private error", str(result.exception))

    def test_individual_reads_use_existing_permission_and_preserve_inventory(self):
        responses = [subprocess.CompletedProcess([], 0, json.dumps({"Parameter": item}), "")
                     for item in published()["Parameters"]]
        with patch.object(config.subprocess, "run", side_effect=responses) as calls:
            self.assertEqual(config.resolve(ACCOUNT, REGION, ENV), COMPLETE)
        self.assertEqual([call.args[0][2] for call in calls.call_args_list], ["get-parameter"] * 3)
        self.assertEqual([call.args[0][4] for call in calls.call_args_list], NAMES)

    def test_individual_denial_or_malformed_response_is_not_absence(self):
        for result in (subprocess.CompletedProcess([], 1, "", "AccessDeniedException: private"),
                       subprocess.CompletedProcess([], 0, "{}", "")):
            with self.subTest(result=result), patch.object(config.subprocess, "run", return_value=result):
                with self.assertRaises(ValueError):
                    config.resolve(ACCOUNT, REGION, ENV)

    def test_command_line_keeps_prepared_bindings_and_emits_nothing_on_read_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            fixture = directory / "fixture.json"
            stub = "#!" + sys.executable + "\n" + '''import json, os, sys
from pathlib import Path
data = json.loads(Path(os.environ['TOOLS_FIXTURE']).read_text())
name = Path(sys.argv[0]).name
if name == 'aws':
    assert sys.argv[1:3] == ['ssm', 'get-parameter']
    key = 'parameters'
else:
    assert sys.argv[1] == 'get' and sys.argv[2] in ('configmap', 'deployment')
    key = sys.argv[2]
if data.get('refuse') == key:
    print('private provider error', file=sys.stderr)
    raise SystemExit(1)
value = data[key]
if key == 'parameters':
    parameter_name = sys.argv[sys.argv.index('--name') + 1]
    if parameter_name in value['InvalidParameters']:
        print('An error occurred (ParameterNotFound)', file=sys.stderr)
        raise SystemExit(1)
    value = {'Parameter': next(p for p in value['Parameters'] if p['Name'] == parameter_name)}
if value is not None:
    print(json.dumps(value))
'''
            for command in ("aws", "kubectl"):
                path = directory / command
                path.write_text(stub)
                path.chmod(0o700)
            environment = {**os.environ, "PATH": str(directory) + os.pathsep + os.defpath, "TOOLS_FIXTURE": str(fixture)}
            payload = {"parameters": MISSING, "configmap": current(), "deployment": deployment()}
            for refusal in (None, "parameters", "configmap", "deployment"):
                with self.subTest(refusal=refusal):
                    fixture.write_text(json.dumps({**payload, "refuse": refusal}))
                    result = subprocess.run([sys.executable, SPEC.origin, ENV, REGION, ACCOUNT], env=environment,
                                            capture_output=True, text=True, timeout=5)
                    if refusal is None:
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout.split(), list(COMPLETE.values()))
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertEqual(result.stdout, "")
                        self.assertNotIn("private provider error", result.stderr)


if __name__ == "__main__":
    unittest.main()
