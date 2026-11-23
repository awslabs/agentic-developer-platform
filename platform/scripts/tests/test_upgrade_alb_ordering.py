"""AWS attachment order must not replace original gateway ingress rules."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "alb-rule-order.py"
SPEC = importlib.util.spec_from_file_location("alb_rule_order", SCRIPT)
ORDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ORDER)
ARN = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/fixture/abc"
GROUPS = ["sg-cccc", "sg-aaaa", "sg-bbbb"]


def fixture(groups=GROUPS, plane="edge"):
    rule = "alb_from_vpc_link" if plane == "edge" else "internal_plane_alb_from_vpc_link"
    route = "/{proxy+}" if plane == "edge" else "/internal/{proxy+}"
    resource = lambda kind, name, rows: {"mode": "managed", "module": ORDER.MODULE, "type": kind, "name": name, "instances": rows}
    return {"resources": [
        resource("aws_security_group", "vpc_link", [{"attributes": {"id": "sg-dddd", "egress": []}}]),
        resource("aws_api_gateway_rest_api", "main", [{"attributes": {"body": json.dumps({"paths": {
            route: {"x-amazon-apigateway-any-method": {"x-amazon-apigateway-integration": {"integrationTarget": ARN}}}}})}}]),
        resource("aws_security_group_rule", rule, [
            {"index_key": index, "attributes": {"id": f"sgrule-{index}", "security_group_rule_id": f"sgr-{index}",
             "security_group_id": group, "source_security_group_id": "sg-dddd", "protocol": "tcp",
             "type": "ingress", "from_port": 80, "to_port": 80}}
            for index, group in enumerate(groups)])]}


class AlbRuleOrderingTests(unittest.TestCase):
    def test_reverse_aws_response_preserves_original_unsorted_count_indexes(self):
        self.assertEqual(ORDER.stable_order(fixture(), ARN, list(reversed(GROUPS))), GROUPS)

    def test_saved_list_preserves_hole_after_auto_mode_frontend_retirement(self):
        state = fixture()
        state["resources"][-1]["instances"].pop(0)
        state["outputs"] = {"release_configuration": {"value": {"internal_alb_arn": ARN, "alb_security_group_ids": GROUPS}}}
        for row in state["resources"][-1]["instances"]:
            row["index_key"] = str(row["index_key"])
        self.assertEqual(ORDER.stable_order(state, ARN, list(reversed(GROUPS))), GROUPS)

    def test_all_sixteen_historical_indexes_remain_in_their_original_order(self):
        attached = [f"sg-{i:017x}" for i in range(15, -1, -1)]
        self.assertEqual(ORDER.stable_order(fixture(attached), ARN, list(reversed(attached))), attached)

    def test_genuinely_new_ownership_is_deterministic(self):
        self.assertEqual(ORDER.stable_order({}, ARN, list(reversed(GROUPS))), sorted(GROUPS))

    def test_new_internal_rule_order_preserves_shared_edge_exclusion(self):
        state = fixture(GROUPS[1:], plane="internal")
        result = ORDER.stable_order(state, ARN, list(reversed(GROUPS)), "internal", GROUPS[:1])
        self.assertEqual([group for group in result if group not in GROUPS[:1]], GROUPS[1:])

    def test_saved_internal_list_preserves_full_historical_order(self):
        state = fixture(GROUPS[1:], plane="internal")
        retained = [GROUPS[1], GROUPS[0], GROUPS[2]]
        state["outputs"] = {"release_configuration": {"value": {"internal_plane_alb_arn": ARN, "internal_plane_alb_security_group_ids": retained}}}
        self.assertEqual(ORDER.stable_order(state, ARN, list(reversed(GROUPS)), "internal", GROUPS[:1]), retained)

    def test_refuses_membership_changes_instead_of_compacting_indexes(self):
        for attached in (GROUPS[:-1], GROUPS + ["sg-eeee"], [GROUPS[0], "sg-ffff", GROUPS[2]]):
            with self.subTest(attached=attached), self.assertRaisesRegex(ValueError, "membership changed"):
                ORDER.stable_order(fixture(), ARN, attached)

    def test_refuses_wrong_alb_and_incomplete_original_ownership(self):
        mutations = [
            lambda state: state["resources"][-1]["instances"].pop(0),
            lambda state: state["resources"][-1]["instances"][1].update(index_key=0),
            lambda state: state["resources"][-1]["instances"][1]["attributes"].update(source_security_group_id="sg-eeee"),
            lambda state: state["resources"][-1]["instances"][1]["attributes"].update(security_group_rule_id=""),
            lambda state: state["resources"][-1]["instances"][1]["attributes"].update(to_port=443),
            lambda state: state["resources"][-1]["instances"][1].update(deposed="retired"),
            lambda state: state["resources"][1]["instances"][0]["attributes"].update(body="{}"),
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                state = fixture()
                mutation(state)
                with self.assertRaises((ValueError, KeyError)):
                    ORDER.stable_order(state, ARN, GROUPS)
        with self.assertRaisesRegex(ValueError, "differs"):
            ORDER.stable_order(fixture(), ARN + "different", GROUPS)

    def test_saved_configuration_must_match_original_native_indexes(self):
        for retained, arn in [(list(reversed(GROUPS)), ARN), (GROUPS, ARN + "other"), (GROUPS[:2], ARN)]:
            with self.subTest(retained=retained, arn=arn):
                state = fixture()
                state["outputs"] = {"release_configuration": {"value": {"internal_alb_arn": arn, "alb_security_group_ids": retained}}}
                with self.assertRaises(ValueError):
                    ORDER.stable_order(state, ARN, GROUPS)

    def test_existing_egress_without_rule_evidence_cannot_be_called_fresh(self):
        state = fixture()
        state["resources"].pop()
        state["resources"][0]["instances"][0]["attributes"]["egress"] = [{"security_groups": GROUPS, "description": "edge"}]
        with self.assertRaisesRegex(ValueError, "no original ingress"):
            ORDER.stable_order(state, ARN, GROUPS)

    def test_attachment_validation_rejects_duplicate_and_excessive_sets(self):
        for attached in ([], [GROUPS[0]] * 2, [f"sg-{i:017x}" for i in range(17)], ["not-sg"], None):
            with self.subTest(attached=attached), self.assertRaises(ValueError):
                ORDER.stable_order({}, ARN, attached)

    @patch.object(ORDER.subprocess, "run")
    def test_only_explicit_missing_key_is_fresh_not_denied_state_access(self, run):
        identity = subprocess.CompletedProcess([], 0, json.dumps({"Account": "123456789012"}), "")
        for error in ("AccessDenied", "Forbidden", "NoSuchBucket", "ExpiredToken"):
            run.side_effect = [identity, subprocess.CompletedProcess([], 1, "", error)]
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, "Cannot read"):
                ORDER.read_state(ARN, "test", "us-east-1")
        run.side_effect = [identity, subprocess.CompletedProcess([], 1, "", "An error occurred (NoSuchKey)")]
        self.assertEqual(ORDER.read_state(ARN, "test", "us-east-1"), {})

    @patch.object(ORDER.subprocess, "run")
    def test_reads_the_original_backend_in_the_verified_account(self, run):
        def aws(command, **kwargs):
            if command[1:3] == ["sts", "get-caller-identity"]:
                return subprocess.CompletedProcess(command, 0, json.dumps({"Account": "123456789012"}), "")
            self.assertEqual(command[command.index("--bucket") + 1], "adp-terraform-state-123456789012")
            self.assertEqual(command[command.index("--key") + 1], "test/modules/gateway/terraform.tfstate")
            Path(command[-1]).write_text(json.dumps(fixture()))
            return subprocess.CompletedProcess(command, 0, "{}", "")
        run.side_effect = aws
        self.assertEqual(ORDER.read_state(ARN, "test", "us-east-1"), fixture())
        run.side_effect = None
        run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"Account": "999999999999"}), "")
        with self.assertRaisesRegex(ValueError, "differs"):
            ORDER.read_state(ARN, "test", "us-east-1")

    def test_wiring_stabilizes_before_writing_either_ssm_list(self):
        # Run the actual shell entrypoint with executable AWS/Python stand-ins;
        # each stable result must be what SSM receives, for both ALBs.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scripts = root / "platform/scripts"
            scripts.mkdir(parents=True)
            for name in ("wire-gateway-alb.sh", "alb-security-groups.sh", "alb-rule-order.py"):
                shutil.copy2(SCRIPT.with_name(name), scripts / name)
            state = fixture()
            internal = fixture(["sg-eeee"], "internal")
            state["resources"].append(internal["resources"][-1])
            body = json.loads(state["resources"][1]["instances"][0]["attributes"]["body"])
            body["paths"].update(json.loads(internal["resources"][1]["instances"][0]["attributes"]["body"])["paths"])
            body["paths"]["/internal/{proxy+}"]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"]["integrationTarget"] = ARN + "internal"
            state["resources"][1]["instances"][0]["attributes"]["body"] = json.dumps(body)
            (root / "state.json").write_text(json.dumps(state))
            stub = root / "aws"
            stub.write_text(f"#!{sys.executable}\n" + '''import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ["ORDER_TEST_ROOT"])
arn = os.environ["ORDER_TEST_ARN"]
groups = json.loads(os.environ["ORDER_TEST_GROUPS"])
query = args[args.index("--query") + 1] if "--query" in args else ""
if args[:2] == ["sts", "get-caller-identity"]:
 print(json.dumps({"Account": "123456789012"}))
elif args[:2] == ["s3api", "get-object"]:
 pathlib.Path(args[-1]).write_text((root / "state.json").read_text()); print("{}")
elif args[:2] == ["ssm", "get-parameter"]:
 print(arn if args[args.index("--name") + 1].endswith("-arn") else "fixture.example.invalid")
elif args[:2] == ["ssm", "put-parameter"]:
 with (root / "writes.jsonl").open("a") as output: output.write(json.dumps(args) + "\\n")
 print("{}")
elif args[:2] == ["elbv2", "describe-tags"]:
 print(arn + "internal")
elif args[:2] == ["elbv2", "describe-load-balancers"]:
 if query == "LoadBalancers[0].SecurityGroups":
  value = ["sg-eeee", groups[0]] if args[args.index("--load-balancer-arns") + 1].endswith("internal") else list(reversed(groups))
  print(json.dumps(value))
 elif query == "LoadBalancers[0].DNSName": print("fixture.example.invalid")
 elif query: print(arn + "internal")
 else: print("{}")
else:
 raise SystemExit("unexpected AWS request")
''')
            stub.chmod(0o755)
            env = {key: value for key, value in os.environ.items() if not key.startswith("AWS_")}
            env.update(PATH=str(root) + os.pathsep + env["PATH"], ORDER_TEST_ROOT=str(root),
                       ORDER_TEST_ARN=ARN, ORDER_TEST_GROUPS=json.dumps(GROUPS),
                       ENVIRONMENT="test", AWS_REGION="us-east-1")
            result = subprocess.run(["bash", str(scripts / "wire-gateway-alb.sh"), "--no-wait"],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            writes = [json.loads(line) for line in (root / "writes.jsonl").read_text().splitlines()]
            values = {args[args.index("--name") + 1]: args[args.index("--value") + 1] for args in writes}
            self.assertEqual(json.loads(values["/adp/test/gateway/internal-alb-security-group-ids"]), GROUPS)
            self.assertEqual(json.loads(values["/adp/test/gateway/internal-plane-alb-security-group-ids"]), ["sg-eeee", GROUPS[0]])


if __name__ == "__main__":
    unittest.main()
