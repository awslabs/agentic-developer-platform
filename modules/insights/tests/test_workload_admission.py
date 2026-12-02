"""SCN-CONT-01/02: optional controller and fail-closed release bindings."""

import importlib.util
import hashlib
import json
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from test_deployment_config import config as deployment_config


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))
SCRIPT = ROOT / "scripts" / "verify_continuous_ingestion.py"
spec = importlib.util.spec_from_file_location("continuous_release", SCRIPT)
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


class ControllerAdmissionTest(unittest.TestCase):
    def test_ci_12_01(self):
        spec = importlib.util.spec_from_file_location("fixture_controller", ROOT / "worker" / "controller.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"server": SimpleNamespace(continuous_router=None)}):
            spec.loader.exec_module(module)

        with patch.dict("os.environ", {}, clear=True), patch.object(module, "continuous_router") as router:
            self.assertEqual(module.run("cell-a"), [])
            router.run_service_tick.assert_not_called()

        with patch.dict("os.environ", {"INSIGHTS_SOURCE_REFRESH_ENABLED": "true"}):
            with patch.object(module, "continuous_router") as router:
                router.run_service_tick.side_effect = [
                    {"feeds": [{"state": "admitted"}], "next_cursor": "product-a"},
                    {"feeds": [{"state": "recovered"}], "next_cursor": None},
                ]
                self.assertEqual([item["state"] for item in module.run("cell-a")], ["admitted", "recovered"])
                self.assertEqual(router.run_service_tick.call_count, 2)
                router.run_service_tick.assert_any_call("cell-a", "product-a")

        workloads = (ROOT / "platform" / "workloads.tf").read_text()
        versions = (ROOT / "platform" / "versions.tf").read_text()
        image = (ROOT / "worker" / "Dockerfile").read_text()
        self.assertIn('default     = false', versions.split('variable "insights_source_refresh_enabled"')[1].split('}')[0])
        self.assertIn('for_each = var.insights_source_refresh_enabled ? merge(', workloads)
        self.assertIn('schedule                      = "* * * * *"', workloads)
        self.assertIn('command           = ["python", "/app/controller.py"]', workloads)
        self.assertIn('image             = local.images["worker"]', workloads)
        self.assertIn('service["worker-reader"]', workloads)
        self.assertIn('INSIGHTS_CELL_ID                = each.value', workloads)
        self.assertIn('controller.py /app/controller.py', image)

    def test_service_selection_uses_workload_identity_without_human_token(self):
        from source_refresh import source_router
        from test_source_refresh import SourceRefreshTest

        fixture = SourceRefreshTest("test_ci_02_01")
        fixture.setUp()
        fixture.enabled = True
        scope = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                 "cell_id": "cell-a", "generation": "1", "interval_seconds": 600,
                 "feeds": [{"source_id": "source-a", "grant_id": "source-a", "binding_generation": 2,
                            "feed": "pipeline.runs.v1"}]}

        class NativeJobs:
            def prepare(self, **kwargs):
                return {"body": {"cutoff": kwargs["cutoff"].isoformat()}}

            def admit(self, **kwargs):
                return "job-1"

            def state(self, job_id):
                return "running"

            def observe(self, job_id):
                return {"state": "running", "product_id": "product-a", "project_id": "project-a",
                        "created_at": fixture.now.isoformat(), "backfill": {"complete": False}}

        gateway = SimpleNamespace(
            selections=lambda cell_id, cursor: {"items": [scope], "next_cursor": None},
            allowed=lambda selected, feed: selected is scope,
            native=lambda selected, feed: NativeJobs())
        router = source_router(fixture.authority, fixture.sink, enabled=lambda: fixture.enabled,
                               interval_seconds=lambda: 600, selection=lambda: None,
                               clock=lambda: fixture.now, opener=fixture.admit, service_gateway=gateway)
        with patch.object(fixture.authority, "authenticate", side_effect=AssertionError("bearer authentication used")):
            result = router.run_service_tick("cell-a")
        self.assertEqual(result["feeds"][0]["state"], "started")
        with self.assertRaises(HTTPException):
            router.run_service_tick("other-cell")

        scope["native_delegations"] = {"adp.delivery": "delegation-a"}
        with self.assertRaises(HTTPException):
            router.run_service_tick("cell-a")


class ContinuousReleaseTest(unittest.TestCase):
    def setUp(self):
        self.env = {"ADP_STAGE": "continuous", "ADP_ENVIRONMENT": "dev", "ADP_MODE": "apply",
                    "ADP_ACCOUNT_ID": "000000000000", "AWS_REGION": "us-east-1", "ADP_SOURCE_REVISION": "a" * 40,
                    "ADP_WORKFLOW_REVISION": "b" * 40, "ADP_CONTRACT_DIGEST": "c" * 64,
                    "ADP_CORRELATION": "fixture-correlation", "GITHUB_REPOSITORY": "fixture/repository",
                    "GITHUB_REPOSITORY_ID": "10", "GITHUB_RUN_ID": "20", "GITHUB_RUN_ATTEMPT": "1",
                    "ADP_CONTINUOUS_FRONTEND_RUN_ID": "11", "ADP_CONTINUOUS_FRONTEND_RUN_ATTEMPT": "1",
                    "ADP_CONTINUOUS_FRONTEND_REVISION": "a" * 40,
                    "ADP_CONTINUOUS_FRONTEND_DEFINITION_REVISION": "b" * 40,
                    "TF_VAR_insights_cell_id": "cell-a", "TF_VAR_enable_worker_repository": "true",
                    "TF_VAR_insights_service_gateway_url": "https://service.example/dev",
                    "TF_VAR_insights_export_gateway_url": "https://service.example/dev/agent",
                    "KUBECONFIG": "/tmp/fixture-kubeconfig",
                    "ADP_CONTINUOUS_SOURCE_CONFIG": "s3://adp-dev-insights-evidence/continuous/v1/source.json",
                    "ADP_CONTINUOUS_CHECKS_SOURCE": "s3://adp-dev-insights-evidence/continuous/v1/checks.json"}
        self.images = {}
        for component in ("EMITTER", "WORKER", "COLLECTOR"):
            self.env["ADP_CONTINUOUS_" + component + "_REVISION"] = "d" * 40
            self.images[component] = ("000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-"
                                      + component.lower() + "@sha256:" + {"EMITTER": "e", "WORKER": "f", "COLLECTOR": "c"}[component] * 64)
            self.env["ADP_CONTINUOUS_" + component + "_IMAGE"] = self.images[component]
        self.env["ADP_CONTINUOUS_GATEWAY_IMAGE"] = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@sha256:" + "e" * 64
        self.env["ADP_CONTINUOUS_GATEWAY_REVISION"] = "a" * 40
        self.env["ADP_CONTINUOUS_GATEWAY_WORKLOAD"] = "fixture/gateway"
        self.source = {"cell_id": "cell-a", "source_revision": "a" * 40, "contract_digest": "c" * 64,
                       "checks_source": "s3://adp-dev-insights-evidence/continuous/v1/checks.json",
                       "native_service_admission": True,
                       "feed_bindings": [{"feed": feed, "connection_id": "fixture", "definition_revision": "d" * 40}
                                         for feed in release.FEEDS]}
        self.checks = {"cell_id": "cell-a", "source_revision": "a" * 40,
                       "definition_revision": "b" * 40, "contract_digest": "c" * 64, "cleanup": "passed",
                       "observations": {check: {"state": "passed", "evidence": "fixture-" + check,
                                                "evidence_verified": True} for check in release.CHECKS},
                       "feeds": [{"id": feed, "outcome": "passed", "evidence_verified": True,
                                  "evidence_ref": "fixture-" + feed} for feed in sorted(release.FEEDS)]}
        self.controller = {"metadata": {"name": "insights-continuous", "namespace": "adp-insights"},
                           "spec": {"schedule": "* * * * *", "jobTemplate": {"spec": {"template": {"spec": {
                               "serviceAccountName": "insights-worker-reader", "containers": [{
                                   "image": self.images["WORKER"], "command": ["python", "/app/controller.py"],
                                   "env": [{"name": name, "value": value} for name, value in {
                                       "INSIGHTS_CELL_ID": "cell-a", "INSIGHTS_SOURCE_REFRESH_ENABLED": "true",
                                       "INSIGHTS_NATIVE_REFRESH_ENABLED": "true",
                                       "INSIGHTS_SERVICE_GATEWAY_URL": "https://service.example/dev",
                                       "INSIGHTS_EXPORT_GATEWAY_URL": "https://service.example/dev/agent",
                                       "INSIGHTS_NATIVE_ADMISSION_URL": "https://insights.invalid"}.items()]}]}}}}}}

    def read(self, arguments):
        if tuple(arguments[:3]) == ("aws", "sts", "get-caller-identity"):
            return json.dumps({"Account": "000000000000"}).encode()
        if tuple(arguments[:3]) == ("aws", "s3", "cp"):
            return json.dumps(self.source if arguments[3].endswith("source.json") else self.checks).encode()
        if tuple(arguments[:3]) == ("aws", "ssm", "get-parameter"):
            return b"frontend.fixture.invalid\n"
        if arguments[0] == "curl":
            return b"<html>fixture</html>"
        if tuple(arguments[:3]) == ("aws", "ecr", "describe-images"):
            repository = arguments[arguments.index("--repository-name") + 1]
            digest = arguments[arguments.index("--image-ids") + 1].split("=", 1)[1]
            tag = "d" * 40 + ("-worker" if repository.endswith("collector") else "")
            if not repository.endswith("collector"):
                tag = "source-" + tag
            if repository == "adp-gateway":
                tag = "a" * 40
            return json.dumps({"imageDetails": [{"imageDigest": digest, "imageTags": [tag]}]}).encode()
        if arguments[0] == "kubectl":
            deployment = arguments[arguments.index("get") + 2]
            if arguments[arguments.index("get") + 1] == "cronjob":
                return json.dumps(self.controller).encode()
            namespace = arguments[arguments.index("-n") + 1]
            image = (self.images["COLLECTOR"] if "devlake" in deployment else
                     self.images["EMITTER"] if deployment.endswith("emitter") else
                     self.images["WORKER"] if deployment.endswith("worker") else
                     self.env["ADP_CONTINUOUS_" + deployment.upper() + "_IMAGE"])
            return json.dumps({"metadata": {"name": deployment, "namespace": namespace, "generation": 3},
                               "spec": {"replicas": 1, "template": {"spec": {"containers": [{"image": image}]}}},
                               "status": {"readyReplicas": 1, "observedGeneration": 3}}).encode()
        raise AssertionError(arguments)

    def test_ci_12_02_exact_bindings_and_independent_observations(self):
        settings = {source: self.env.get(target, "{}" if source in deployment_config.JSON_SETTINGS
                    else "false" if source in deployment_config.BOOLEAN_SETTINGS else "")
                    for target, source in deployment_config.SETTINGS.items()}
        settings["ADP_INSIGHTS_ADDITIONAL_CELL_IDS"] = "[]"
        parameter = {"Name": "/adp/dev/insights/deployment-config", "Version": 1, "Type": "String",
                     "ARN": "arn:aws:ssm:us-east-1:000000000000:parameter/adp/dev/insights/deployment-config",
                     "Value": json.dumps({"schema_version": 1, "account_id": "000000000000",
                                          "region": "us-east-1", "environment": "dev", "settings": settings})}
        with tempfile.TemporaryDirectory() as directory:
            # Prove the loader supplies bindings from AWS without inherited
            # release settings; keep the independent observations below.
            environment = {key: value for key, value in self.env.items() if key not in deployment_config.SETTINGS}
            environment.update({"RUNNER_TEMP": directory, "GITHUB_ENV": directory + "/job-env"})
            deployment_config.configure(environment, lambda _: json.dumps({"Parameter": parameter}).encode())
            loaded = dict(line.split("=", 1) for line in pathlib.Path(environment["GITHUB_ENV"]).read_text().splitlines())
        for component in ("EMITTER", "WORKER", "COLLECTOR"):
            self.assertEqual(loaded["ADP_CONTINUOUS_" + component + "_REVISION"], "d" * 40)
        self.assertEqual(loaded["ADP_CONTINUOUS_FRONTEND_RUN_ID"], "11")
        with patch.object(release, "frontend_release", return_value={"source_revision": "a" * 40}):
            result = release.verify(environment | loaded, self.read)
        self.assertEqual(set(result["observations"]), set(release.CHECKS))
        self.assertEqual(result["images"], {key.lower(): value for key, value in self.images.items()})
        workflow = (ROOT.parent.parent / ".github/workflows/insights-deploy.yml").read_text()
        self.assertIn("run: python3 modules/insights/scripts/read_deployment_config.py", workflow)
        self.assertIn("verify_continuous_ingestion.py verify", workflow)
        self.assertNotIn("ADP_CONTINUOUS_FRONTEND_WORKLOAD", loaded)
        deploy = (ROOT / "deploy.sh").read_text()
        self.assertIn('"-var=insights_native_refresh_enabled=true"', deploy)

    def test_ci_12_02_missing_or_changed_inputs_never_qualify(self):
        frontend = patch.object(release, "frontend_release", return_value={"source_revision": "a" * 40})
        frontend.start()
        self.addCleanup(frontend.stop)
        for key in ("ADP_CONTRACT_DIGEST", "ADP_CONTINUOUS_SOURCE_CONFIG", "ADP_CONTINUOUS_CHECKS_SOURCE",
                    "ADP_CONTINUOUS_WORKER_REVISION", "ADP_CONTINUOUS_COLLECTOR_IMAGE", "TF_VAR_insights_cell_id",
                    "TF_VAR_insights_service_gateway_url", "TF_VAR_insights_export_gateway_url"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                release.preflight(self.env | {key: ""}, self.read)
        with self.assertRaisesRegex(ValueError, "SOURCE_CONFIG"):
            release.preflight(self.env | {"ADP_CONTINUOUS_SOURCE_CONFIG": "s3://foreign/source.json"}, self.read)
        removed = self.source["feed_bindings"].pop()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            release.preflight(self.env, self.read)
        self.source["feed_bindings"].append(removed)
        self.source["native_service_admission"] = False
        with self.assertRaisesRegex(ValueError, "incomplete"):
            release.preflight(self.env, self.read)
        self.source["native_service_admission"] = True
        self.controller["spec"]["schedule"] = "*/5 * * * *"
        with self.assertRaisesRegex(ValueError, "controller"):
            release.verify(self.env, self.read)
        self.controller["spec"]["schedule"] = "* * * * *"
        del self.checks["observations"]["CONT-06"]
        with self.assertRaisesRegex(ValueError, "incomplete"):
            release.verify(self.env, self.read)

    def test_ci_12_02_upgrade_and_native_evidence_contracts(self):
        from src.orchestration.delivery_contract import WorkflowDeliveryEvidence
        from src.orchestration.deployment_runtime_contract import ReleaseArtifact

        original = self.images["WORKER"]
        installed = original.rsplit("@", 1)[0] + "@sha256:" + "a" * 64
        self.images["WORKER"] = installed
        with patch.object(release, "frontend_release", return_value={"source_revision": "a" * 40}):
            release.preflight(self.env, self.read)
            with self.assertRaisesRegex(ValueError, "pinned image"):
                release.verify(self.env, self.read)
            self.images["WORKER"] = "unreviewed.invalid/worker@sha256:" + "a" * 64
            with self.assertRaisesRegex(ValueError, "pinned image"):
                release.preflight(self.env, self.read)
            self.images["WORKER"] = original
            result = release.verify(self.env, self.read)
        delivery, summary = release.evidence_documents(self.env, result)
        self.assertEqual(WorkflowDeliveryEvidence.model_validate(delivery).schema_version, 2)
        self.assertEqual({row["id"] for row in summary["checks"]}, set(release.CHECKS))
        self.assertEqual({row["id"] for row in summary["feeds"]}, release.FEEDS)
        self.assertEqual(summary["gateway_revision"], delivery["source_revision"])
        self.assertNotIn("deployed_components", delivery)
        self.assertEqual(summary["deployed_components"]["frontend"], {"source_revision": "a" * 40})
        self.checks["feeds"][0]["evidence_verified"] = False
        with patch.object(release, "frontend_release", return_value={"source_revision": "a" * 40}):
            with self.assertRaisesRegex(ValueError, "incomplete"):
                release.verify(self.env, self.read)

        served = b"<html>fixture</html>"
        receipt = {"schema_version": 1, "repository_id": 10, "run_id": 11, "run_attempt": 1,
                   "source_revision": "a" * 40, "workflow_revision": "b" * 40,
                   "workflow_path": ".github/workflows/gateway-frontend-deploy.yml",
                   "account_id": "000000000000", "region": "us-east-1",
                   "resource_id": "adp-dev-eks-cluster/adp-gateway", "component": "gateway-frontend",
                   "assets": {"index.html": hashlib.sha256(served).hexdigest()}, "produced_at": "2026-11-25T00:00:00+00:00"}
        self.assertEqual(ReleaseArtifact.model_validate(receipt).component, "gateway-frontend")
        store = SimpleNamespace(read=lambda **kwargs: (json.dumps(receipt).encode(), "hash", "fixture-ref"))
        self.assertEqual(release.frontend_release(self.env, self.read, store)["source_revision"], "a" * 40)
        receipt["source_revision"] = "d" * 40
        with self.assertRaisesRegex(ValueError, "identity"):
            release.frontend_release(self.env, self.read, store)
        receipt["source_revision"] = "a" * 40
        receipt["assets"]["index.html"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "served asset"):
            release.frontend_release(self.env, self.read, store)

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(release, "verify", return_value=result), patch.dict("os.environ", self.env | {"RUNNER_TEMP": directory}), \
                    patch.object(sys, "argv", [str(SCRIPT), "verify"]):
                release.main()
            artifact = json.loads((pathlib.Path(directory) / "insights-continuous-delivery/delivery.json").read_text())
            qualification = json.loads((pathlib.Path(directory) / "insights-continuous/summary.json").read_text())
            self.assertEqual(WorkflowDeliveryEvidence.model_validate(artifact).schema_version, 2)
            self.assertEqual(qualification, summary)
            self.assertNotEqual(artifact, qualification)

    def test_ci_12_02_service_admission_replays_but_revocation_denies(self):
        from test_native_refresh import NativeRefreshTest
        from service_admission import ServiceAdmissionClient
        from insights.scripts.publish_ci_evidence import publish_native_page

        fixture = NativeRefreshTest("test_ci_03_01")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        page = fixture.native | {"policy_revision": "delegation:delivery-grant:1"}
        client = ServiceAdmissionClient(fixture.gateway, fixture.scope, fixture.evidence, clock=lambda: fixture.now)
        options = {"product_id": "product-a", "policy_revision": page["policy_revision"],
                   "base_url": "https://insights.invalid", "token": None, "client": client}
        first = publish_native_page(page, **options)
        self.assertEqual(first["state"], "admitted")
        self.assertEqual(publish_native_page(page, **options), first)
        fixture.scopes = []
        with self.assertRaises(httpx.HTTPStatusError) as denial:
            publish_native_page(page, **options)
        self.assertEqual(denial.exception.response.status_code, 403)
        self.assertIsNotNone(fixture.evidence.upload_manifest("tenant-a", "project-a", first["admission_id"]))


if __name__ == "__main__":
    unittest.main()
