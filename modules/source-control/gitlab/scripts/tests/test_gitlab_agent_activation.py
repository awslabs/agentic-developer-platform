"""Exercise native activation with fake providers; never invoke a model or agent."""
import copy
import io
import json
from types import SimpleNamespace

import pytest

from test_deploy_gitlab_automation import ACCOUNT, Runtime, module, plan


class Activation(Runtime):
    def __init__(self, path):
        super().__init__(path, actions=["no-op"])
        self.source = "a" * 40
        self.instance = self.variables["gitlab_instance"]
        self.legacy_webhook_secret_enabled = False
        self.args = SimpleNamespace(env="test", region="us-east-1", worker_installation_directory=str(path))
        self.variables["webhook_url"] = "https://fixture.execute-api.us-east-1.amazonaws.com/test/gitlab"
        self.expected = module.configuration(self.variables)
        self.record_value = {
            "account": ACCOUNT, "region": "us-east-1", "environment": "test", "source_sha": self.source,
            "state_lineage": "original-webhook", "phase": "ready", "scaledjob_uid": "original-worker",
            "gateway_image": "gateway@sha256:" + "b" * 64, "worker_image": "worker@sha256:" + "c" * 64,
        }
        self.write_record()
        self.job = {
            "metadata": {"name": "agent-scaledjob", "namespace": "adp-agents", "uid": "original-worker", "annotations": {}},
            "spec": {"jobTargetRef": {"template": {"spec": {"serviceAccountName": "agent-authority-worker-sa",
                     "containers": [{"name": "agent-worker", "image": self.record_value["worker_image"]}]}}}},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }
        self.deployments = {}
        for name in ("bedrockgateway", "gitlab-home-reconciler"):
            self.deployments[name] = {
                "metadata": {"uid": "original-" + name, "resourceVersion": "1"},
                "spec": {"replicas": 1, "template": {"metadata": {"annotations": {"retained": "yes"}}, "spec": {
                    "serviceAccountName": "gitlab-home-reconciler" if name.endswith("reconciler") else "gateway",
                    "containers": [{"image": self.record_value["gateway_image"], "command": ["python", "-m", "src.gitlab.home_worker"]}]}}},
                "status": {"readyReplicas": 1},
            }
        self.config = {
            "metadata": {"name": "adp-gitlab-runtime", "namespace": "adp-gateway", "uid": "original-config", "resourceVersion": "1",
                         "labels": {"app.kubernetes.io/part-of": "adp-gitlab"}},
            "data": {"FEATURE_GITLAB_ENABLED": "true", "unrelated": "retained"},
        }
        self.intents = {"tenant:paused": {"enabled": False, "revision": 3, "personas": ["agent-codex-developer"]},
                        "tenant:preparation": {"enabled": False, "revision": 2, "credential_preparation_project_id": 9}}
        self.native_calls = []
        self.fail_label = None
        self.preparation = ""
        self.function = {
            "arn": f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:gitlab", "role": self.variables["role_arns"]["webhook_role_name"],
        }
        def output(value):
            return {"value": value}
        self.states = {
            "platform": {"outputs": {"eks_cluster_name": output("fixture"), "vpc_id": output("vpc-fixture")}},
            "gateway": {"outputs": {"release_configuration": output({**self.expected["gateway_configuration"], "orchestration_agent_authority_enabled": True})}},
            "webhook-ingress": {
                "lineage": "original-webhook", "outputs": {
                    "release_configuration": output({**self.expected["webhook_configuration"], "agent_authority_enabled": True, "agent_authority_runtime_ready": True}),
                    "gitlab_webhook_url": output(self.variables["webhook_url"])},
                "resources": [{"type": "aws_lambda_function", "name": "gitlab_webhook", "instances": [{"attributes": self.function}]}],
            },
        }
        (path / "gitlab-automation.plan.json").write_text(json.dumps(plan(["no-op"])))

    def write_record(self):
        (self.work / "worker-installation.json").write_text(json.dumps(self.record_value))

    def client(self, name):
        assert name in ("eks", "lambda")
        return self

    def get_function_configuration(self, *, FunctionName):
        assert FunctionName == self.function["arn"]
        return {"Role": self.function["role"], "State": "Active", "Environment": {"Variables": {
            "ADP_GITLAB_AUTOMATION_TABLE": self.expected["runtime_config_map"]["ADP_GITLAB_AUTOMATION_TABLE"],
            "ADP_GITLAB_AUTOMATION_INSTANCE": self.instance}}}

    def describe_cluster(self, *, name):
        return {"cluster": {"arn": f"arn:aws:eks:us-east-1:{ACCOUNT}:cluster/{name}", "resourcesVpcConfig": {"vpcId": "vpc-fixture"}}}

    def verify_registry_ownership(self, *, ready=False):
        assert ready

    def verify_retained_states(self):
        self.native_calls.append(([], "retained-state-check"))

    def command(self, args, **kwargs):
        assert kwargs["label"] == "activation-kubeconfig"
        return ""

    def wait_for(self, label, predicate, timeout):
        assert predicate()

    def kubectl(self, args, **kwargs):
        label = kwargs["label"]
        self.native_calls.append((args, label))
        if label == self.fail_label:
            raise module.gitlab.InstallError("injected runtime failure")
        if label == "activation-worker":
            return json.dumps(self.job)
        if label in ("activation-bedrockgateway", "activation-gitlab-home-reconciler", "activation-owner-recheck", "activation-rollout-owner"):
            return json.dumps(self.deployments[args[2]])
        if label == "activation-home-role":
            return json.dumps({"metadata": {"annotations": {"eks.amazonaws.com/role-arn": self.variables["role_arns"]["home_reconciler_role_name"]}}})
        if label in ("activation-runtime-before", "activation-runtime-recheck", "activation-runtime-final"):
            return json.dumps(self.config)
        if label == "activation-preparation-retained":
            return self.preparation
        if label == "activation-product-intents":
            return json.dumps(self.intents)
        if label == "activation-runtime-apply":
            patch = json.loads(args[-1])
            assert patch[0]["value"] == self.config["metadata"]["uid"]
            assert patch[1]["value"] == self.config["metadata"]["resourceVersion"]
            self.config["data"] = patch[-1]["value"]
            return ""
        if label == "activation-rollout":
            patch = json.loads(args[-1])
            deployment = self.deployments[args[2]]
            assert patch[0]["value"] == deployment["metadata"]["uid"]
            deployment["spec"]["template"]["metadata"]["annotations"] = patch[-1]["value"]
            return ""
        if label == "activation-reconciliation-health":
            return '{"pending_or_failed":0}'
        if label in ("activation-source", "activation-rollout-ready", "activation-runtime-readback", "activation-reconcile"):
            return ""
        raise AssertionError((args, label))


def public_health(monkeypatch):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: io.BytesIO(b'{"status":"healthy"}'))


def test_activation_preserves_hpa_product_pauses_and_unrelated_config(tmp_path, monkeypatch):
    runtime = Activation(tmp_path)
    public_health(monkeypatch)
    expected_intents = copy.deepcopy(runtime.intents)
    runtime.plan_runtime_activation()
    assert not any(args and args[0] == "patch" for args, _ in runtime.native_calls)
    runtime.deployments["bedrockgateway"]["spec"]["replicas"] = 3
    runtime.apply_runtime_activation()
    assert runtime.deployments["bedrockgateway"]["spec"]["replicas"] == 3
    assert runtime.config["data"]["unrelated"] == "retained"
    assert runtime.intents == expected_intents
    assert runtime.receipt["activation_performed"] is True
    assert runtime.receipt["stages"]["runtime-activation"]["agent_triggers"] == 0
    assert runtime.receipt["stages"]["runtime-activation"]["model_calls"] == 0
    for value in runtime.deployments.values():
        assert value["spec"]["template"]["metadata"]["annotations"]["retained"] == "yes"
    patches = len([args for args, _ in runtime.native_calls if args and args[0] == "patch"])
    runtime.plan_runtime_activation()
    runtime.apply_runtime_activation()
    assert len([args for args, _ in runtime.native_calls if args and args[0] == "patch"]) == patches


def test_maintenance_workers_are_preserved_and_reported(tmp_path, monkeypatch):
    runtime = Activation(tmp_path)
    public_health(monkeypatch)
    runtime.record_value["phase"] = "maintenance"
    runtime.write_record()
    runtime.job["metadata"]["annotations"]["autoscaling.keda.sh/paused"] = "true"
    runtime.job["status"]["conditions"] = []
    runtime.plan_runtime_activation()
    runtime.apply_runtime_activation()
    assert runtime.receipt["stages"]["runtime-activation"]["worker_phase"] == "maintenance"
    assert runtime.job["metadata"]["annotations"] == {"autoscaling.keda.sh/paused": "true"}


@pytest.mark.parametrize("fault", ["plan", "gateway_wiring", "worker_phase", "worker_image", "worker_sidecar", "worker_duplicate", "gateway_image", "source", "foreign_runtime", "credential_shadow"])
def test_activation_refuses_missing_or_changed_prerequisites_before_first_write(tmp_path, fault):
    runtime = Activation(tmp_path)
    if fault == "plan":
        (tmp_path / "gitlab-automation.plan.json").write_text(json.dumps(plan()))
    elif fault == "gateway_wiring":
        runtime.states["gateway"]["outputs"]["release_configuration"]["value"]["gitlab_automation_table"] = ""
    elif fault == "worker_phase":
        runtime.record_value["phase"] = "admitting"
        runtime.write_record()
    elif fault == "worker_image":
        runtime.job["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]["image"] = "stale"
    elif fault in ("worker_sidecar", "worker_duplicate"):
        containers = runtime.job["spec"]["jobTargetRef"]["template"]["spec"]["containers"]
        containers.append({"name": "agent-worker" if fault == "worker_duplicate" else "sidecar", "image": runtime.record_value["worker_image"]})
        if fault == "worker_sidecar":
            containers[0]["image"] = "stale"
    elif fault == "gateway_image":
        runtime.deployments["bedrockgateway"]["spec"]["template"]["spec"]["containers"][0]["image"] = "stale"
    elif fault == "source":
        runtime.fail_label = "activation-source"
    elif fault == "foreign_runtime":
        runtime.config["data"]["ADP_GITLAB_AUTOMATION_TABLE"] = "foreign"
    else:
        runtime.preparation = json.dumps({"data": {"ADP_GITLAB_AUTOMATION_WRITER_ROLE": "foreign"}})
    with pytest.raises(module.gitlab.InstallError):
        runtime.plan_runtime_activation()
    assert not any(args and args[0] == "patch" for args, _ in runtime.native_calls)


@pytest.mark.parametrize("fault", ["config_uid", "config_data", "gateway_template", "worker_uid"])
def test_activation_detects_races_before_first_write(tmp_path, fault):
    runtime = Activation(tmp_path)
    runtime.plan_runtime_activation()
    if fault == "config_uid":
        runtime.config["metadata"]["uid"] = "replacement"
    elif fault == "config_data":
        runtime.config["data"]["unrelated"] = "new-owner-value"
    elif fault == "gateway_template":
        runtime.deployments["bedrockgateway"]["spec"]["template"]["spec"]["containers"][0]["image"] = "new-owner-image"
    else:
        runtime.job["metadata"]["uid"] = "replacement"
    with pytest.raises(module.gitlab.InstallError):
        runtime.apply_runtime_activation()
    assert not any(args and args[0] == "patch" for args, _ in runtime.native_calls)


def test_failure_after_configuration_records_real_partial_activation(tmp_path):
    runtime = Activation(tmp_path)
    runtime.plan_runtime_activation()
    runtime.fail_label = "activation-rollout-ready"
    with pytest.raises(module.gitlab.InstallError):
        runtime.apply_runtime_activation()
    assert runtime.receipt["activation_performed"] is True
    assert runtime.receipt["stages"]["runtime-configuration"]["status"] == "passed"
    assert "runtime-activation" not in runtime.receipt["stages"]
    assert runtime.config["data"]["ADP_GITLAB_AUTOMATION_TABLE"] == "adp-test-gitlab-automation"


def test_native_selection_does_not_create_legacy_secret_but_existing_consumers_are_retained():
    assert module.legacy_webhook_selected({"resources": []}) is False
    for resource in (
        {"type": "aws_secretsmanager_secret", "name": "gitlab_webhook_secret", "instances": [{}]},
        {"type": "aws_lambda_function", "name": "gitlab_webhook", "instances": [{"attributes": {
            "environment": [{"variables": {"ADP_GITLAB_PROJECT_REGISTRY_ENABLED": "true"}}]}}]},
    ):
        assert module.legacy_webhook_selected({"resources": [resource]}) is True


@pytest.mark.parametrize("plan_only", [False, True])
def test_internal_runtime_stage_replans_but_never_applies_infrastructure_again(tmp_path, monkeypatch, plan_only):
    runtime = Activation(tmp_path)
    public_health(monkeypatch)
    for name, value in {"dry_run": False, "import_existing_iam": False, "iam_import_manifest": None,
                        "prepare_credentials": False, "activate_runtime": True, "import_only": False,
                        "plan_only": plan_only}.items():
        setattr(runtime.args, name, value)
    monkeypatch.setattr(runtime, "discover", lambda: None)
    plans = []
    monkeypatch.setattr(runtime, "plan_module", lambda: plans.append("fresh") or tmp_path / "fresh.tfplan")
    monkeypatch.setattr(runtime, "apply_module", lambda *a: pytest.fail("runtime activation must not replay infrastructure apply"))
    runtime.run()
    assert plans == ["fresh"]
    assert runtime.receipt["status"] == ("planned" if plan_only else "complete")
    if plan_only:
        assert not any(args and args[0] == "patch" for args, _ in runtime.native_calls)
