"""Image prerequisites must not select or claim the agent-context runtime."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "platform/scripts"
spec = importlib.util.spec_from_file_location("context_upgrade_state", SCRIPTS / "upgrade-state.py")
state = importlib.util.module_from_spec(spec)
spec.loader.exec_module(state)
sys.path.insert(0, str(SCRIPTS / "release"))
import upgrade as release_upgrade
import worker_door_build as builder

ACCOUNT, REGION, ENV = "123456789012", "us-east-1", "dev"


def fixture():
    name = f"adp-{ENV}-agent-context-context-mcp"
    project_arn = f"arn:aws:codebuild:{REGION}:{ACCOUNT}:project/{name}-build"
    values = {
        "aws_ecr_repository": {"id": name, "name": name, "arn": f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/{name}"},
        "aws_ecr_lifecycle_policy": {"id": name, "repository": name, "policy": json.dumps(builder.lifecycle_policy())},
        "aws_codebuild_project": {"id": project_arn, "arn": project_arn, "name": name + "-build",
                                  "service_role": f"arn:aws:iam::{ACCOUNT}:role/adp-{ENV}-codebuild-agent-context-context-mcp"},
    }
    return {"lineage": "original-builder", "serial": 1, "outputs": {}, "resources": [
        {"mode": "managed", "module": "module.images_build", "type": kind, "name": "agent_context_images",
         "instances": [{"index_key": "context-mcp", "attributes": attributes}]}
        for kind, attributes in values.items()]}


RUNTIME = {"resources": [{"mode": "managed", "type": "aws_s3_bucket", "module": "module.s3_files",
                          "name": "platform_data", "instances": [{"attributes": {"id": "runtime-data"}}]}]}


class ContextBuilderScopeTests(unittest.TestCase):
    def classify(self, data):
        return builder.build_only_state(data, account=ACCOUNT, region=REGION, environment=ENV)

    def test_only_complete_original_target_builder_is_exempted(self):
        self.assertTrue(self.classify(fixture()))
        self.assertFalse(self.classify({}))
        self.assertFalse(self.classify(RUNTIME))
        mixed = fixture()
        mixed["resources"] += RUNTIME["resources"]
        self.assertFalse(self.classify(mixed))
        self.assertFalse(self.classify({"resources": [{"type": "unrecognized"}]}))

    def test_partial_foreign_duplicate_deposed_and_other_image_builders_fail_closed(self):
        mutations = [
            lambda value: value["resources"].pop(),
            lambda value: value["resources"][0]["instances"][0]["attributes"].update(arn="arn:foreign"),
            lambda value: value["resources"][2]["instances"][0]["attributes"].update(service_role="arn:foreign"),
            lambda value: value["resources"][1]["instances"][0]["attributes"].update(policy="{}"),
            lambda value: value["resources"][0]["instances"][0].update(deposed="old"),
            lambda value: value["resources"].append(copy.deepcopy(value["resources"][0])),
            lambda value: value["resources"][0]["instances"][0].update(index_key="other-image"),
        ]
        for mutate in mutations:
            value = fixture()
            mutate(value)
            with self.subTest(mutation=mutate), self.assertRaises(ValueError):
                self.classify(value)

    def prepare(self, directory, context, portable=False):
        platform = {"outputs": {"eks_cluster_name": {"value": "adp-dev-eks-cluster"}}, "resources": [
            {"mode": "managed", "type": "aws_eks_cluster", "name": "main", "instances": [
                {"attributes": {"id": "adp-dev-eks-cluster", "name": "adp-dev-eks-cluster", "version": "1.35"}}]}]}
        states = {"dev/platform/terraform.tfstate": platform, "dev/modules/agent-context/terraform.tfstate": context}
        def aws(*args):
            if args[:2] == ("sts", "get-caller-identity"):
                return {"Account": ACCOUNT}
            if args[:2] == ("s3api", "list-objects-v2"):
                return {"Contents": [{"Key": key} for key in states]}
            if args[:2] == ("s3api", "get-object"):
                Path(args[-1]).write_text(json.dumps(states[args[args.index("--key") + 1]]))
                return {}
            if args[:2] == ("eks", "describe-cluster"):
                return {"cluster": {"status": "ACTIVE", "resourcesVpcConfig": {
                    "endpointPublicAccess": False, "endpointPrivateAccess": True, "publicAccessCidrs": []}}}
            raise AssertionError("Unexpected AWS call: " + str(args[:2]))
        with patch.object(state, "aws", aws), patch.dict(os.environ, {"ADP_PORTABLE_RELEASE_CONFIG": str(portable).lower()}), \
                patch.object(state, "integration_snapshot", return_value={"secrets": {}, "mappings": {}}):
            state.prepare(SimpleNamespace(directory=directory, account=ACCOUNT, region=REGION, environment=ENV))
        return aws, states

    def test_source_and_published_upgrade_scope_preserves_builder_without_runtime_or_rbac(self):
        for portable in (False, True):
            with self.subTest(portable=portable), tempfile.TemporaryDirectory() as directory:
                self.prepare(directory, fixture(), portable)
                folder = Path(directory)
                snapshot = json.loads((folder / "integration-before.json").read_text())
                self.assertIn("agent-context", snapshot["modules"])
                self.assertEqual(snapshot["preserved_image_builders"], ["agent-context"])
                self.assertEqual(json.loads((folder / "agent-context-before.tfstate").read_text()), fixture())
                self.assertFalse(json.loads((folder / "agent-factory.tfvars.json").read_text())["enable_agent_context_rbac"])
                command = 'set -eu; source "$1/context.env"; source "$2"; fail() { exit 17; }; resolve_deploy_scope; echo "$DEPLOY_AGENT_CONTEXT"'
                env = {**os.environ, "UPDATE_MODE": "true", "AGENT_CONTEXT_ENABLED": "true"}
                run = subprocess.run(["bash", "-c", command, "test", directory, str(SCRIPTS / "upgrade-scope.sh")],
                                     text=True, capture_output=True, env=env)
                self.assertEqual((run.returncode, run.stdout.strip()), (0, "false"), run.stderr)
                run = subprocess.run(["bash", "-c", command, "test", directory, str(SCRIPTS / "upgrade-scope.sh")],
                                     text=True, capture_output=True, env={**env, "AGENT_CONTEXT_ONLY": "true"})
                self.assertEqual(run.returncode, 17, "Builder-only state must not qualify for runtime-only update")

    def test_actual_runtime_remains_selected_and_partial_builder_stops_before_scope_export(self):
        with tempfile.TemporaryDirectory() as directory:
            self.prepare(directory, RUNTIME)
            self.assertIn("agent-context", (Path(directory) / "context.env").read_text())
            self.assertTrue(json.loads((Path(directory) / "agent-factory.tfvars.json").read_text())["enable_agent_context_rbac"])
        with tempfile.TemporaryDirectory() as directory:
            partial = fixture()
            partial["resources"].pop()
            with self.assertRaisesRegex(ValueError, "Partial"):
                self.prepare(directory, partial)
            self.assertFalse((Path(directory) / "context.env").exists())

    def test_core_verification_requires_original_builder_state_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            aws, states = self.prepare(directory, fixture())
            args = SimpleNamespace(directory=directory, require_module=[])
            with patch.object(state, "aws", aws), patch.object(state, "integration_snapshot", return_value={"secrets": {}, "mappings": {}}):
                state.verify(args)
                with self.assertRaisesRegex(ValueError, "do not establish"):
                    state.verify(SimpleNamespace(directory=directory, require_module=["agent-context"]))
                states["dev/modules/agent-context/terraform.tfstate"]["serial"] = 2
                with self.assertRaisesRegex(ValueError, "builder state changed"):
                    state.verify(args)

    def test_internal_release_gate_exempts_only_original_complete_builder(self):
        for key, context, allowed in [
            ("dev/modules/agent-context/terraform.tfstate", fixture(), True),
            ("dev/agent-context/terraform.tfstate", fixture(), False),
            ("dev/modules/agent-context/terraform.tfstate", RUNTIME, False),
            ("dev/modules/agent-context/terraform.tfstate", {"resources": [{"type": "unknown"}]}, False),
            ("dev/modules/agent-context/terraform.tfstate", {**fixture(), "resources": fixture()["resources"] + RUNTIME["resources"]}, False),
            ("dev/modules/agent-context/terraform.tfstate", {**fixture(), "resources": fixture()["resources"][:2]}, False),
        ]:
            with self.subTest(key=key, allowed=allowed):
                s3 = Mock()
                s3.get_paginator.return_value.paginate.return_value = [{"Contents": [{"Key": key}]}]
                s3.get_object.return_value = {"Body": Mock(read=Mock(return_value=json.dumps(context).encode()))}
                if allowed:
                    release_upgrade.check_module_scope(s3, f"adp-terraform-state-{ACCOUNT}")
                else:
                    with self.assertRaises(ValueError):
                        release_upgrade.check_module_scope(s3, f"adp-terraform-state-{ACCOUNT}")


if __name__ == "__main__":
    unittest.main()
