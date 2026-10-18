import runpy
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
WORKFLOWS = ROOT / ".github/workflows"
operator_sequence = runpy.run_path(str(ROOT / "modules/tools/scripts/release_scope.py"))["operator_sequence"]
platform_push_deferred = runpy.run_path(str(ROOT / "modules/tools/scripts/release_scope.py"))["platform_push_deferred"]


class OperatorSequenceTests(unittest.TestCase):
    def test_mixed_push_defers_but_schema_only_runs_automatically(self):
        self.assertTrue(platform_push_deferred(["modules/tools/platform/schemas/github.yaml",
                                                "modules/tools/agentcore/infra/browser.tf"]))
        self.assertFalse(platform_push_deferred(["modules/tools/platform/schemas/github.yaml"]))

    def test_real_bootstrap_change_defers_schema_push(self):
        changed = ["modules/tools/platform/schemas/github.yaml",
                   "platform/automation-infra/shared-tools-deployment.tf"]
        self.assertTrue(platform_push_deferred(changed))
        self.assertEqual([step["component"] for step in operator_sequence(changed)],
                         ["protected bootstrap", "platform targets"])

    def test_provider_apply_precedes_changed_interceptor_and_target_sync(self):
        changed = ["modules/tools/platform/bootstrap/shared-tools-build.tf",
                   "modules/tools/agentcore/agentcore_tools/handler.py",
                   "modules/tools/interceptor/tools_interceptor/handler.py"]
        steps = operator_sequence(changed)
        self.assertEqual([step["component"] for step in steps],
                         ["protected bootstrap", "shared Lambda and Browser", "interceptor", "platform targets"])
        self.assertEqual(steps[1]["workflow"], "shared-agentcore-tools-deploy.yml")
        self.assertEqual(steps[1]["trigger"], "dispatch apply")
        self.assertEqual(steps[-1]["trigger"], "dispatch apply after shared runtime receipt")
        for step in steps:
            if step["workflow"] is not None:
                self.assertTrue((WORKFLOWS / step["workflow"]).is_file())

    def test_schema_only_selects_push_apply_without_shared_dispatch(self):
        steps = operator_sequence(["modules/tools/platform/schemas/credentials.yaml"])
        self.assertEqual(steps, [{"component": "platform targets", "workflow": "tools-platform-deploy.yml",
                                  "trigger": "dispatch apply with native approval"}])

    def test_worker_client_and_door_use_actual_workflows(self):
        steps = operator_sequence(["modules/tools/task-sdk/protocol.mjs",
                                   "modules/agent-context/context_mcp/handler.py"])
        self.assertEqual([step["workflow"] for step in steps],
                         ["agent-worker-image.yml", "agent-context-deploy.yml"])
        self.assertEqual([step["trigger"] for step in steps], ["push image build", "dispatch"])


if __name__ == "__main__":
    unittest.main()
