"""Exercise default enablement, explicit opt-outs and target-bound discovery."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[3]
HELPER = ROOT / "modules/gateway/scripts/live-explanation-config.py"
SPEC = importlib.util.spec_from_file_location("live_explanation_config", HELPER)
config = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(config)
ACCOUNT, REGION, ENV, CLUSTER = "123456789012", "us-east-1", "test", "adp-test-eks-cluster"
VPC = "vpc-0123456789abcdef0"
EKS = {"cluster": {"arn": f"arn:aws:eks:{REGION}:{ACCOUNT}:cluster/{CLUSTER}",
                   "resourcesVpcConfig": {"vpcId": VPC},
                   "kubernetesNetworkConfig": {"serviceIpv4Cidr": "172.20.0.0/16"}}}
NETWORK = {"Vpcs": [{"VpcId": VPC, "OwnerId": ACCOUNT, "CidrBlockAssociationSet": [
    {"CidrBlock": "10.80.0.0/16", "CidrBlockState": {"State": "associated"}},
    {"CidrBlock": "100.64.0.0/16", "CidrBlockState": {"State": "associated"}},
    {"CidrBlock": "10.90.0.0/16", "CidrBlockState": {"State": "disassociating"}},
]}]}


def parameter(suffix, value):
    return {"Parameter": {"Name": f"/adp/{ENV}/gateway/{suffix}", "Value": value}}


class LiveExplanationConfigTests(unittest.TestCase):
    def test_absent_flag_enables_but_explicit_false_does_not(self):
        for response, expected in ((None, "true"), (parameter("feature-agent-explanations", "true"), "true"),
                                   (parameter("feature-agent-explanations", "false"), "false")):
            with self.subTest(response=response), patch.object(config, "aws", return_value=response) as read:
                self.assertEqual(config.feature(ENV, REGION), expected)
                read.assert_called_once_with(REGION, "ssm", "get-parameter", "--name",
                                             f"/adp/{ENV}/gateway/feature-agent-explanations")

    def test_invalid_or_mismatched_ssm_values_do_not_enable(self):
        for response in (parameter("feature-agent-explanations", "yes"), parameter("feature-agent-explanations", " "),
                         parameter("another-setting", "false"), {"Parameter": {}}, {}):
            with self.subTest(response=response), patch.object(config, "aws", return_value=response), self.assertRaises(ValueError):
                config.feature(ENV, REGION)

    def test_only_parameter_not_found_selects_defaults(self):
        responses = [
            ("An error occurred (ParameterNotFound) when calling GetParameter", True),
            ("An error occurred (AccessDeniedException) when calling GetParameter", False),
            ("Could not connect to the endpoint URL", False),
        ]
        for error, missing in responses:
            with self.subTest(error=error), patch.object(config.subprocess, "run", return_value=subprocess.CompletedProcess([], 254, "", error)):
                if missing:
                    self.assertIsNone(config.aws(REGION, "ssm", "get-parameter", "--name", "example"))
                else:
                    with self.assertRaises(RuntimeError):
                        config.feature(ENV, REGION)

    def test_explicit_cidrs_and_explicit_closed_allowlist_never_discover(self):
        for value, expected in (("10.80.4.0/24", "10.80.4.0/24"), (" ", ""),
                                ("10.80.4.0/24, 10.80.5.0/24", "10.80.4.0/24,10.80.5.0/24")):
            with self.subTest(value=value), patch.object(config, "aws", return_value=parameter("agent-control-cluster-pod-cidrs", value)) as read:
                self.assertEqual(config.cidrs(ENV, REGION, ACCOUNT, CLUSTER), expected)
                self.assertEqual(read.call_count, 1)

    def test_malformed_override_does_not_fall_back_to_wider_vpc(self):
        for value in ("not-a-cidr", "10.80.4.1/24", "10.80.4.0/24,"):
            with self.subTest(value=value), patch.object(config, "aws", return_value=parameter("agent-control-cluster-pod-cidrs", value)) as read:
                with self.assertRaises(ValueError):
                    config.cidrs(ENV, REGION, ACCOUNT, CLUSTER)
                self.assertEqual(read.call_count, 1)

    def test_missing_allowlist_uses_only_associated_target_vpc_pod_ranges(self):
        with patch.object(config, "aws", side_effect=[None, EKS, NETWORK]) as read:
            self.assertEqual(config.cidrs(ENV, REGION, ACCOUNT, CLUSTER), "10.80.0.0/16,100.64.0.0/16")
        self.assertEqual(read.call_args_list[1].args, (REGION, "eks", "describe-cluster", "--name", CLUSTER))
        self.assertEqual(read.call_args_list[2].args, (REGION, "ec2", "describe-vpcs", "--vpc-ids", VPC))

    def test_foreign_cluster_or_vpc_stops_discovery(self):
        for kind in ("cluster-account", "cluster-region", "vpc-owner", "vpc-id", "ambiguous-vpc"):
            cluster, network = copy.deepcopy(EKS), copy.deepcopy(NETWORK)
            if kind == "cluster-account":
                cluster["cluster"]["arn"] = cluster["cluster"]["arn"].replace(ACCOUNT, "999999999999")
            elif kind == "cluster-region":
                cluster["cluster"]["arn"] = cluster["cluster"]["arn"].replace(REGION, "eu-west-1")
            elif kind == "vpc-owner":
                network["Vpcs"][0]["OwnerId"] = "999999999999"
            elif kind == "vpc-id":
                network["Vpcs"][0]["VpcId"] = "vpc-00000000"
            else:
                network["Vpcs"].append(copy.deepcopy(network["Vpcs"][0]))
            with self.subTest(kind=kind), patch.object(config, "aws", side_effect=[None, cluster, network]), self.assertRaises(ValueError):
                config.cidrs(ENV, REGION, ACCOUNT, CLUSTER)

    def test_missing_or_unsafe_vpc_ranges_stop_discovery(self):
        for value in (None, "0.0.0.0/0", "127.0.0.0/8", "169.254.0.0/16", "8.8.0.0/16", "invalid"):
            network = copy.deepcopy(NETWORK)
            network["Vpcs"][0]["CidrBlockAssociationSet"] = [] if value is None else [
                {"CidrBlock": value, "CidrBlockState": {"State": "associated"}},
            ]
            with self.subTest(value=value), patch.object(config, "aws", side_effect=[None, EKS, network]), self.assertRaises(ValueError):
                config.cidrs(ENV, REGION, ACCOUNT, CLUSTER)

    def test_discovery_errors_do_not_return_a_default_network(self):
        for responses in ([RuntimeError("SSM unavailable")], [None, RuntimeError("EKS unavailable")],
                          [None, EKS, RuntimeError("EC2 unavailable")]):
            with patch.object(config, "aws", side_effect=responses), self.assertRaises(RuntimeError):
                config.cidrs(ENV, REGION, ACCOUNT, CLUSTER)

    def test_both_real_renderer_commands_resolve_defaults_and_preserve_opt_out(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            control = temp / "adp-gateway-control"
            control.mkdir()
            shutil.copyfile(HELPER, control / HELPER.name)
            fake = temp / "aws"
            fake.write_text('''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
responses = json.loads(os.environ['AWS_TEST_RESPONSES'])
key = ' '.join(args[:2])
value = responses[key]
if value is None:
    print('An error occurred (ParameterNotFound) when calling GetParameter', file=sys.stderr)
    sys.exit(254)
if 'Error' in value:
    print('An error occurred (' + value['Error'] + ') when calling GetParameter', file=sys.stderr)
    sys.exit(254)
print(json.dumps(value))
''')
            fake.chmod(0o700)
            env = {**os.environ, "ROOT_DIR": str(ROOT), "RUNNER_TEMP": directory, "AWS_REGION": REGION,
                   "ACCOUNT_ID": ACCOUNT, "EKS_CLUSTER": CLUSTER, "ENVIRONMENT": ENV,
                   "PATH": directory + os.pathsep + os.environ["PATH"]}
            for path in (ROOT / "platform/scripts/deploy-all.sh", ROOT / ".github/workflows/gateway-deploy.yml"):
                for setting, variable, supplied, expected in (
                    ("feature", "FEATURE_AGENT_EXPLANATIONS_ENABLED", None, "true"),
                    ("feature", "FEATURE_AGENT_EXPLANATIONS_ENABLED", parameter("feature-agent-explanations", "false"), "false"),
                    ("feature", "FEATURE_AGENT_EXPLANATIONS_ENABLED", {"Error": "AccessDeniedException"}, None),
                    ("cidrs", "AGENT_CONTROL_CLUSTER_POD_CIDRS", None, "10.80.0.0/16,100.64.0.0/16"),
                    ("cidrs", "AGENT_CONTROL_CLUSTER_POD_CIDRS", parameter("agent-control-cluster-pod-cidrs", " "), ""),
                    ("cidrs", "AGENT_CONTROL_CLUSTER_POD_CIDRS", parameter("agent-control-cluster-pod-cidrs", "10.80.4.0/24"), "10.80.4.0/24"),
                    ("cidrs", "AGENT_CONTROL_CLUSTER_POD_CIDRS", {"Error": "AccessDeniedException"}, None),
                ):
                    with self.subTest(renderer=path.name, setting=setting, supplied=supplied):
                        command = re.search(rf'^\s*{variable}=\$\(python3 [^\n]+ \\\n[^\n]+\)', path.read_text(), re.MULTILINE)
                        self.assertIsNotNone(command)
                        env["AWS_TEST_RESPONSES"] = json.dumps({"ssm get-parameter": supplied, "eks describe-cluster": EKS, "ec2 describe-vpcs": NETWORK})
                        result = subprocess.run(["bash", "-c", "set -euo pipefail\n" + command[0] + f'\nprintf "%s" "${variable}"'],
                                                env=env, cwd=ROOT, text=True, capture_output=True)
                        if expected is None:
                            self.assertNotEqual(result.returncode, 0)
                            self.assertEqual(result.stdout, "")
                            self.assertIn("Cannot resolve live explanation", result.stderr)
                            continue
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual(result.stdout, expected)


if __name__ == "__main__":
    unittest.main()
