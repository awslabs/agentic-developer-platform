"""Verify release evidence is bound to one checked deployment attempt."""

import importlib.util
import pathlib
import unittest


MODULE = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = pathlib.Path(__file__).resolve().parents[3] / ".github" / "workflows" / "insights-deploy.yml"
spec = importlib.util.spec_from_file_location("insights_release_evidence", MODULE / "scripts" / "release_evidence.py")
evidence_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence_module)
ACCOUNT = "000000000000"
REGION = "us-east-1"
CLUSTER = "adp-dev-eks-cluster"
ENV = {
    "ADP_SOURCE_REVISION": "a" * 40,
    "ADP_WORKFLOW_REVISION": "b" * 40,
    "ADP_ACCOUNT_ID": ACCOUNT,
    "ADP_ENVIRONMENT": "dev",
    "AWS_REGION": REGION,
    "GITHUB_REPOSITORY_ID": "10",
    "GITHUB_RUN_ID": "20",
    "GITHUB_RUN_ATTEMPT": "1",
    "ADP_INPUT_ENVIRONMENT": "dev",
    "ADP_INPUT_STAGE": "infra",
    "ADP_INPUT_MODE": "apply",
    "ADP_INPUT_IMAGE": "",
    "ADP_CORRELATION": "engine-1",
}
EMITTER_IMAGE = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-dev-insights-emitter@sha256:" + "a" * 64
WORKER_IMAGE = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-dev-insights-worker@sha256:" + "b" * 64


def read(parts):
    if parts[0] == "sts":
        return {"Account": ACCOUNT}
    return {"cluster": {"name": CLUSTER, "arn": f"arn:aws:eks:{REGION}:{ACCOUNT}:cluster/{CLUSTER}"}}


class ReleaseContractTest(unittest.TestCase):
    def test_installed_worker_receipt_requires_exact_ready_image(self):
        environment = ENV | {"ADP_INPUT_STAGE": "worker", "ADP_INPUT_IMAGE": WORKER_IMAGE,
                             "KUBECONFIG": "/tmp/reviewed-kubeconfig"}
        deployment = {"metadata": {"name": "insights-worker", "generation": 2},
                      "spec": {"replicas": 1, "template": {"spec": {"containers": [{"image": WORKER_IMAGE}]}}},
                      "status": {"readyReplicas": 1, "observedGeneration": 2}}

        def observe(parts):
            if parts[0] == "kubectl":
                self.assertEqual(parts[-4:], ["deployment", "insights-worker", "-o", "json"])
                return deployment
            return read(parts)

        _, release = evidence_module.evidence(environment, observe)
        self.assertEqual(release["image_digest"], "sha256:" + "b" * 64)
        self.assertEqual(release["workload"]["ready_replicas"], 1)
        self.assertEqual(release["workload"]["image"], WORKER_IMAGE)
        for invalid in (deployment | {"status": {"readyReplicas": 0, "observedGeneration": 2}},
                        deployment | {"spec": {"replicas": 1, "template": {"spec": {"containers": [{"image": EMITTER_IMAGE}]}}}}):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(ValueError, "not ready"):
                    evidence_module.evidence(environment, lambda parts: invalid if parts[0] == "kubectl" else read(parts))
        with self.assertRaisesRegex(ValueError, "selected service"):
            evidence_module.evidence(environment | {"ADP_INPUT_IMAGE": EMITTER_IMAGE}, read)

    def test_context_and_release_bind_same_run_and_actual_module_files(self):
        context, release = evidence_module.evidence(ENV, read)
        self.assertEqual(context["resource_id"], CLUSTER + "/adp-insights")
        self.assertEqual(context["inputs"], {"environment": "dev", "stage": "infra", "mode": "apply", "image": ""})
        self.assertEqual(context["correlation"], "engine-1")
        self.assertEqual(release["run_id"], context["run_id"])
        self.assertEqual(release["workflow_revision"], context["workflow_revision"])
        self.assertIn("platform/workloads.tf", release["assets"])
        self.assertIsNone(release["image_digest"])

    def test_mismatched_account_or_cluster_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "identity"):
            evidence_module.evidence(ENV | {"ADP_ACCOUNT_ID": "111111111111"}, read)
        with self.assertRaisesRegex(ValueError, "cluster"):
            evidence_module.evidence(ENV, lambda parts: {"Account": ACCOUNT} if parts[0] == "sts" else
                                     {"cluster": {"name": CLUSTER, "arn": "wrong"}})

    def test_explicit_disable_receipt_does_not_claim_an_image_release(self):
        environment = ENV | {"ADP_INPUT_STAGE": "disable-continuous"}
        context, release = evidence_module.evidence(environment, read)
        self.assertEqual(context["inputs"]["stage"], "disable-continuous")
        self.assertEqual(release["stage"], "disable-continuous")
        self.assertIsNone(release["image_digest"])
        with self.assertRaisesRegex(ValueError, "stage and image"):
            evidence_module.evidence(environment | {"ADP_INPUT_IMAGE": WORKER_IMAGE}, read)

    def test_workflow_has_scoped_dispatch_and_run_bound_artifacts(self):
        workflow = WORKFLOW.read_text()
        self.assertIn("github.ref == format('refs/heads/{0}', github.event.repository.default_branch)", workflow)
        self.assertIn("github.event_name == 'workflow_dispatch'", workflow)
        self.assertIn("options: [dev, prod]", workflow)
        self.assertIn("options: [infra, emitter, worker, distiller, continuous, disable-continuous, verify]", workflow)
        self.assertIn('"$ADP_STAGE" == disable-continuous', workflow)
        self.assertIn("rollout status", workflow)
        self.assertIn('git show "$ADP_WORKFLOW_REVISION:.github/workflows/insights-deploy.yml"', workflow)
        self.assertIn("adp-deployment-context-${{ github.run_attempt }}", workflow)
        self.assertIn("adp-release-insights-${{ github.run_attempt }}", workflow)
        self.assertIn("if: env.ADP_MODE == 'apply'", workflow)
        self.assertIn("uses: ./.github/actions/trusted-deployment", workflow)
        self.assertIn("run: python3 modules/insights/scripts/read_deployment_config.py", workflow)
        self.assertNotIn("vars.ADP_INSIGHTS_ROLE_BOUNDARIES", workflow)


if __name__ == "__main__":
    unittest.main()
