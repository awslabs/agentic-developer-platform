"""Existing enrollment maintenance never replays infrastructure or worker setup."""

import copy
import hashlib
import io
import json
from types import SimpleNamespace

import pytest

from test_deploy_gitlab_automation import ACCOUNT, PreparationRuntime, module, plan


class Refresh(PreparationRuntime):
    def __init__(self, path):
        super().__init__(path)
        self.expected = module.configuration(self.variables)["runtime_config_map"]
        self.args = SimpleNamespace(**vars(self.args), dry_run=False, plan_only=False, import_existing_iam=False,
                                    iam_import_manifest=None, import_only=False, refresh_native_credentials=True)
        self.home["metadata"].update(generation=1)
        self.home["spec"]["replicas"] = 1
        self.home["status"] = {"readyReplicas": 1, "updatedReplicas": 1, "availableReplicas": 1, "observedGeneration": 1}
        container = self.home["spec"]["template"]["spec"]["containers"][0]
        container["envFrom"] += [{"configMapRef": {"name": "adp-gitlab-runtime", "optional": True}},
                                 {"configMapRef": {"name": module.PREPARATION_CONFIG, "optional": True}}]
        container["env"] = [{"name": "FEATURE_GITLAB_ENABLED", "value": "true"}, {"name": "UNRELATED", "value": "keep"}]
        self.gateway = copy.deepcopy(self.home)
        self.gateway["metadata"]["uid"] = "original-gateway"
        self.gateway["spec"]["template"]["spec"]["serviceAccountName"] = "gateway-sa"
        self.configs = {
            "bedrockgateway-config": {"metadata": {"uid": "base-config", "resourceVersion": "1"}, "data": {"UNCHANGED": "value"}},
            "adp-gitlab-runtime": {
                "metadata": {"name": "adp-gitlab-runtime", "namespace": "adp-gateway", "uid": "original-runtime", "resourceVersion": "1",
                             "labels": {"app.kubernetes.io/part-of": "adp-gitlab"}, "annotations": {"owner": "keep"}},
                "data": {**{k: v for k, v in self.expected.items() if k != module.NATIVE_READERS_KEY}, "UNRELATED": "keep"}},
            module.PREPARATION_CONFIG: None,
        }
        self.accounts = {name: {"metadata": {"uid": name + "-uid", "annotations": {"eks.amazonaws.com/role-arn": self.variables["role_arns"][role]}}}
                         for name, role in (("gateway-sa", "gateway_role_name"), ("gitlab-home-reconciler", "home_reconciler_role_name"))}
        self.worker = {"metadata": {"uid": "worker-uid", "annotations": {"autoscaling.keda.sh/paused": "true"}},
                       "spec": {"original_worker_configuration": "retained"}}
        self.intents = {"tenant:product": {"enabled": False, "revision": 7, "personas": ["agent-codex-developer"]}}
        self.environment = copy.deepcopy(self.configs["adp-gitlab-runtime"]["data"])
        self.bucket = "original-state"
        self.state_bytes = json.dumps(self.existing).encode()
        self.receipt["gitlab-automation_state"] = {"key": "test/modules/gitlab-automation/terraform.tfstate", "sha256": hashlib.sha256(self.state_bytes).hexdigest()}
        self.write_plan()
        self.patch_race = None
        self.source_mismatch_images = set()

    def write_plan(self, document=None):
        (self.work / "gitlab-automation.plan.json").write_text(json.dumps(document or plan(["no-op"])))

    def client(self, name):
        if name == "s3":
            return SimpleNamespace(get_object=lambda **kwargs: {"Body": io.BytesIO(self.state_bytes)})
        return super().client(name)

    def verify_registry_ownership(self, *, ready=False):
        assert ready

    def kubectl(self, args, *, label, **kwargs):
        self.native_calls.append((args, label))
        if args[0] == "get":
            kind, name = args[1:3]
            if kind == "deployment":
                return json.dumps(self.home if name == "gitlab-home-reconciler" else self.gateway)
            if kind == "serviceaccount":
                return json.dumps(self.accounts[name])
            if kind == "configmap":
                value = self.configs.get(name)
                return json.dumps(value) if value is not None else ""
            if kind == "scaledjob":
                return json.dumps(self.worker)
        if label == "activation-product-intents":
            return json.dumps(self.intents)
        if label == "native-refresh-source":
            deployment = self.home if args[1] == "deployment/gitlab-home-reconciler" else self.gateway
            if not self.source_valid or deployment["spec"]["template"]["spec"]["containers"][0]["image"] in self.source_mismatch_images:
                raise module.gitlab.InstallError("matching source unavailable")
            return ""
        if label == "native-refresh-environment":
            expected, permitted = map(json.loads, args[-2:])
            module.require(all(self.environment.get(k) == v for k, v in expected.items()), "Existing automation environment changed")
            module.require(self.environment.get(module.NATIVE_READERS_KEY) in permitted, "Untracked native credential reader environment")
            return ""
        if args[0] == "patch":
            if self.patch_race:
                self.patch_race()
                self.patch_race = None
            document = self.configs[args[2]] if args[1] == "configmap" else self.home
            changed = copy.deepcopy(document)
            for patch in json.loads(args[-1]):
                keys = patch["path"].strip("/").split("/")
                target = changed
                for key in keys[:-1]:
                    target = target[int(key)] if isinstance(target, list) else target[key]
                key = keys[-1]
                if patch["op"] == "test":
                    module.require(target[key] == patch["value"], "Kubernetes CAS rejected concurrent change")
                else:
                    assert patch["op"] in {"add", "replace"}
                    target[key] = patch["value"]
            changed["metadata"]["resourceVersion"] = str(int(document["metadata"]["resourceVersion"]) + 1)
            document.clear()
            document.update(changed)
            return ""
        if args[:2] == ["rollout", "status"]:
            assert args[2] == "deployment/gitlab-home-reconciler"
            self.environment = copy.deepcopy(self.configs["adp-gitlab-runtime"]["data"])
            return ""
        raise AssertionError((args, label))


def mutations(runtime):
    return [args for args, _ in runtime.native_calls if args[0] in {"patch", "create", "apply", "delete"}]


def test_refresh_adds_only_exact_readers_rolls_reconciler_and_preserves_pauses(tmp_path):
    runtime = Refresh(tmp_path)
    original_config = copy.deepcopy(runtime.configs["adp-gitlab-runtime"]["data"])
    original_worker, original_intent, original_gateway = map(copy.deepcopy, (runtime.worker, runtime.intents, runtime.gateway))
    runtime.plan_native_credentials_refresh()
    assert mutations(runtime) == []
    runtime.apply_native_credentials_refresh()
    changed = runtime.configs["adp-gitlab-runtime"]["data"]
    assert changed == {**original_config, module.NATIVE_READERS_KEY: runtime.expected[module.NATIVE_READERS_KEY]}
    assert (runtime.worker, runtime.intents, runtime.gateway) == (original_worker, original_intent, original_gateway)
    assert [row[1:3] for row in mutations(runtime)] == [["configmap", "adp-gitlab-runtime"], ["deployment", "gitlab-home-reconciler"]]
    assert runtime.receipt["stages"]["native-credentials-refresh"]["terraform_apply"] is False
    assert not any("--once" in args for args, _ in runtime.native_calls)
    count = len(mutations(runtime))
    runtime.plan_native_credentials_refresh()
    runtime.apply_native_credentials_refresh()
    assert len(mutations(runtime)) == count


def test_exact_output_addition_is_reported_without_state_apply(tmp_path):
    runtime = Refresh(tmp_path)
    document = plan(["no-op"])
    document["output_changes"] = {"runtime_config_map": {"actions": ["update"], "before": {
        k: v for k, v in runtime.expected.items() if k != module.NATIVE_READERS_KEY}, "after": runtime.expected, "after_unknown": False}}
    runtime.write_plan(document)
    runtime.plan_native_credentials_refresh()
    assert runtime.native_refresh["output_only_delta"] == ["runtime_config_map"]
    assert runtime.calls == []


@pytest.mark.parametrize("fault", ["dirty", "resource_plan", "output_plan", "state", "policy", "role", "source", "not_enrolled",
                                   "reader", "explicit_shadow", "config_shadow", "secret_shadow", "role_owner", "source_image", "unhealthy", "runtime_owner", "runtime_shadow"])
def test_refresh_refuses_drift_before_any_mutation(tmp_path, fault):
    runtime = Refresh(tmp_path)
    if fault == "dirty":
        runtime.source_dirty = True
    elif fault == "resource_plan":
        runtime.write_plan(plan(["update"]))
    elif fault == "output_plan":
        document = plan(["no-op"])
        document["output_changes"] = {"gateway_configuration": {"actions": ["update"], "after": {}}}
        runtime.write_plan(document)
    elif fault == "state":
        runtime.state_bytes = b'{}'
    elif fault == "policy":
        runtime.policies[next(iter(runtime.policies))] = {}
    elif fault == "role":
        runtime.role_ids[next(iter(runtime.role_ids))] = "replaced-role"
    elif fault == "source":
        runtime.source_valid = False
    elif fault == "not_enrolled":
        runtime.configs["adp-gitlab-runtime"]["data"].pop("ADP_GITLAB_AUTOMATION_TABLE")
    elif fault == "reader":
        runtime.configs["adp-gitlab-runtime"]["data"][module.NATIVE_READERS_KEY] = "[]"
    elif fault == "explicit_shadow":
        runtime.home["spec"]["template"]["spec"]["containers"][0]["env"].append({"name": module.NATIVE_READERS_KEY, "value": runtime.expected[module.NATIVE_READERS_KEY]})
    elif fault == "config_shadow":
        runtime.configs["bedrockgateway-config"]["data"][module.NATIVE_READERS_KEY] = runtime.expected[module.NATIVE_READERS_KEY]
    elif fault == "secret_shadow":
        runtime.home["spec"]["template"]["spec"]["containers"][0]["envFrom"].append({"secretRef": {"name": "unreviewed"}})
    elif fault == "role_owner":
        runtime.accounts["gitlab-home-reconciler"]["metadata"]["annotations"]["eks.amazonaws.com/role-arn"] += "-foreign"
    elif fault == "source_image":
        runtime.home["spec"]["template"]["spec"]["containers"][0]["image"] = "gateway:latest"
    elif fault == "unhealthy":
        runtime.home["status"]["updatedReplicas"] = 0
    elif fault == "runtime_owner":
        runtime.configs["adp-gitlab-runtime"]["metadata"]["labels"]["app.kubernetes.io/part-of"] = "foreign"
    else:
        runtime.environment[module.NATIVE_READERS_KEY] = runtime.expected[module.NATIVE_READERS_KEY]
    with pytest.raises(module.gitlab.InstallError):
        runtime.plan_native_credentials_refresh()
    assert mutations(runtime) == []


@pytest.mark.parametrize("fault", ["config", "config_owner", "deployment", "intent", "worker_pause", "source_input", "service_account"])
def test_refresh_refuses_racing_changes_before_first_write(tmp_path, fault):
    runtime = Refresh(tmp_path)
    runtime.plan_native_credentials_refresh()
    if fault == "config":
        runtime.configs["adp-gitlab-runtime"]["data"]["UNRELATED"] = "new-owner-value"
    elif fault == "config_owner":
        runtime.configs["adp-gitlab-runtime"]["metadata"]["uid"] = "replacement"
    elif fault == "deployment":
        runtime.home["spec"]["template"]["metadata"]["annotations"]["new-owner"] = "changed"
    elif fault == "intent":
        runtime.intents["tenant:product"]["revision"] += 1
    elif fault == "worker_pause":
        runtime.worker["metadata"]["annotations"].clear()
    elif fault == "source_input":
        runtime.configs["bedrockgateway-config"]["data"]["UNCHANGED"] = "changed"
    else:
        runtime.accounts["gitlab-home-reconciler"]["metadata"]["uid"] = "replaced-account"
    with pytest.raises(module.gitlab.InstallError, match="changed after preview"):
        runtime.apply_native_credentials_refresh()
    assert mutations(runtime) == []


def test_cas_rejects_change_after_final_preview_without_overwrite(tmp_path):
    runtime = Refresh(tmp_path)
    runtime.plan_native_credentials_refresh()
    def race():
        runtime.configs["adp-gitlab-runtime"]["metadata"]["resourceVersion"] = "500"
        runtime.configs["adp-gitlab-runtime"]["data"]["UNRELATED"] = "new-owner-value"
    runtime.patch_race = race
    with pytest.raises(module.gitlab.InstallError, match="CAS rejected"):
        runtime.apply_native_credentials_refresh()
    assert runtime.configs["adp-gitlab-runtime"]["data"]["UNRELATED"] == "new-owner-value"
    assert module.NATIVE_READERS_KEY not in runtime.configs["adp-gitlab-runtime"]["data"]
    assert len(mutations(runtime)) == 1


def test_partial_config_write_converges_with_fresh_preview_without_replay(tmp_path):
    runtime = Refresh(tmp_path)
    runtime.configs["adp-gitlab-runtime"]["data"][module.NATIVE_READERS_KEY] = runtime.expected[module.NATIVE_READERS_KEY]
    runtime.plan_native_credentials_refresh()
    runtime.apply_native_credentials_refresh()
    assert [row[1:3] for row in mutations(runtime)] == [["deployment", "gitlab-home-reconciler"]]


def test_mode_never_applies_terraform_or_reinstalls_workers(tmp_path):
    runtime = Refresh(tmp_path)
    runtime.discover = lambda: None
    runtime.plan_module = lambda: runtime.work / "unused-saved-plan"
    runtime.apply_module = lambda _: pytest.fail("Runtime refresh must never apply Terraform")
    runtime.runtime_worker = lambda: pytest.fail("Runtime refresh must not require worker reinstallation")
    runtime.run()
    assert runtime.receipt["status"] == "complete"


def test_plan_only_never_patches_existing_runtime(tmp_path):
    runtime = Refresh(tmp_path)
    runtime.args.plan_only = True
    runtime.discover = lambda: None
    runtime.plan_module = lambda: runtime.work / "unused-saved-plan"
    runtime.apply_module = lambda _: pytest.fail("Preview must never apply Terraform")
    runtime.run()
    assert runtime.receipt["status"] == "planned" and mutations(runtime) == []


def test_gateway_hpa_scaling_is_preserved_without_rollout(tmp_path):
    runtime = Refresh(tmp_path)
    runtime.plan_native_credentials_refresh()
    runtime.gateway["spec"]["replicas"] = 3
    runtime.gateway["status"].update(readyReplicas=3, updatedReplicas=3, availableReplicas=3)
    runtime.apply_native_credentials_refresh()
    assert runtime.gateway["spec"]["replicas"] == 3
    assert not any(row[1:3] == ["deployment", "bedrockgateway"] for row in mutations(runtime))


def test_owner_metadata_race_during_rollout_is_reported_without_rollback(tmp_path):
    runtime = Refresh(tmp_path)
    runtime.plan_native_credentials_refresh()
    original = runtime.kubectl
    def concurrently_changed(args, **kwargs):
        if args[:2] == ["rollout", "status"]:
            runtime.configs["adp-gitlab-runtime"]["metadata"]["annotations"]["new-owner"] = "changed"
        return original(args, **kwargs)
    runtime.kubectl = concurrently_changed
    with pytest.raises(module.gitlab.InstallError, match="changed during"):
        runtime.apply_native_credentials_refresh()
    assert runtime.configs["adp-gitlab-runtime"]["metadata"]["annotations"]["new-owner"] == "changed"
    assert len(mutations(runtime)) == 2


@pytest.mark.parametrize("flags", [["--prepare-credentials"], ["--activate-runtime"], ["--worker-installation-directory", "/unused"],
                                   ["--import-existing-iam"], ["--import-only"], ["--dry-run"]])
def test_maintenance_cli_rejects_other_installation_modes_before_discovery(tmp_path, monkeypatch, flags):
    monkeypatch.setattr(module, "AutomationInstaller", lambda *_: pytest.fail("Conflicting mode must fail before discovery"))
    assert module.main(["--account", ACCOUNT, "--work-dir", str(tmp_path), "--refresh-native-credentials", *flags]) == 1


def old_reconciler(runtime):
    old = runtime.image[:-64] + "b" * 64
    runtime.home["spec"]["template"]["spec"]["containers"][0]["image"] = old
    runtime.source_mismatch_images.add(old)
    return old


def test_owned_healthy_old_reconciler_follows_only_source_verified_gateway(tmp_path):
    runtime = Refresh(tmp_path)
    old = old_reconciler(runtime)
    original = copy.deepcopy(runtime.home["spec"])
    runtime.plan_native_credentials_refresh()
    source_reads = [args[1] for args, label in runtime.native_calls if label == "native-refresh-source"]
    assert source_reads == ["deployment/bedrockgateway"]
    assert runtime.native_refresh["image"] == runtime.image and runtime.native_refresh["image"] != old
    runtime.apply_native_credentials_refresh()
    expected = copy.deepcopy(original)
    expected["template"]["spec"]["containers"][0]["image"] = runtime.image
    expected["template"]["metadata"]["annotations"][module.NATIVE_READERS_MARKER] = runtime.native_refresh["marker"]
    assert runtime.home["spec"] == expected
    assert any(args[1] == "deployment/gitlab-home-reconciler" and label == "native-refresh-source" for args, label in runtime.native_calls)
    patches = mutations(runtime)
    assert len(patches) == 2
    assert any(item["op"] == "replace" and item["path"] == "/spec/template/spec/containers/0/image"
               and item["value"] == runtime.image for item in json.loads(patches[1][-1]))


@pytest.mark.parametrize("when", ["preview", "after_config"])
def test_gateway_source_race_does_not_roll_reconciler_to_an_unreviewed_image(tmp_path, when):
    runtime = Refresh(tmp_path)
    old = old_reconciler(runtime)
    runtime.plan_native_credentials_refresh()
    def gateway_change():
        runtime.gateway["spec"]["template"]["spec"]["containers"][0]["image"] = runtime.image[:-64] + "c" * 64
    if when == "preview":
        gateway_change()
    else:
        runtime.patch_race = gateway_change
    with pytest.raises(module.gitlab.InstallError, match="changed"):
        runtime.apply_native_credentials_refresh()
    assert runtime.home["spec"]["template"]["spec"]["containers"][0]["image"] == old
    assert not any(row[1:3] == ["deployment", "gitlab-home-reconciler"] for row in mutations(runtime))


@pytest.mark.parametrize("already_written", ["config", "image", "config_and_image"])
def test_partial_image_and_config_refresh_converges_from_fresh_observation(tmp_path, already_written):
    runtime = Refresh(tmp_path)
    if already_written == "config":
        old_reconciler(runtime)
    if "config" in already_written:
        runtime.configs["adp-gitlab-runtime"]["data"][module.NATIVE_READERS_KEY] = runtime.expected[module.NATIVE_READERS_KEY]
    runtime.plan_native_credentials_refresh()
    runtime.apply_native_credentials_refresh()
    assert runtime.home["spec"]["template"]["spec"]["containers"][0]["image"] == runtime.image
    assert runtime.environment[module.NATIVE_READERS_KEY] == runtime.expected[module.NATIVE_READERS_KEY]
    assert len(mutations(runtime)) == (2 if already_written == "image" else 1)
    count = len(mutations(runtime))
    runtime.plan_native_credentials_refresh()
    runtime.apply_native_credentials_refresh()
    assert len(mutations(runtime)) == count
