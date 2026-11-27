import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

spec = importlib.util.spec_from_file_location(
    "skypilot_image_update",
    Path(__file__).parents[1] / "infra/scripts/update_skypilot_image.py",
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
IMAGE = "example.invalid/skypilot@sha256:" + "a" * 64


def runner(fail_rollout=False, conflict=False):
    calls = []
    current = {
        "metadata": {"resourceVersion": "12", "generation": 3},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {"name": "authenticated-transport", "image": "unchanged"},
                        {"name": "skypilot-api", "image": "previous"},
                    ]
                }
            }
        },
    }

    def run(args, **kwargs):
        calls.append(args)
        if (conflict and "patch" in args) or (
            fail_rollout and "rollout" in args and len(calls) == 3
        ):
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, json.dumps(current), "")

    return calls, run


def test_dry_run_is_server_only_and_preserves_transport():
    calls, run = runner()
    result = module.update("skypilot", IMAGE, dry_run=True, run=run)
    assert result["rollout_verified"] is False
    assert len(calls) == 2 and "--dry-run=server" in calls[1]
    patch = json.loads(calls[1][calls[1].index("-p") + 1])
    changes = [p for p in patch if p["op"] != "test"]
    assert changes == [
        {
            "op": "replace",
            "path": "/spec/template/spec/containers/1/image",
            "value": IMAGE,
        }
    ]


def test_concurrent_deployment_conflict_stops_without_rollout_or_rollback():
    calls, run = runner(conflict=True)
    with pytest.raises(subprocess.CalledProcessError):
        module.update("skypilot", IMAGE, run=run)
    assert len(calls) == 2


def test_failed_rollout_restores_previous_image_with_generation_guard():
    calls, run = runner(fail_rollout=True)
    with pytest.raises(subprocess.CalledProcessError):
        module.update("skypilot", IMAGE, run=run)
    rollback = json.loads(calls[3][calls[3].index("-p") + 1])
    assert rollback[0] == {"op": "test", "path": "/metadata/generation", "value": 3}
    assert rollback[1]["value"] == IMAGE
    assert rollback[2]["value"] == "previous"
    assert "rollout" in calls[4]


@pytest.mark.parametrize(
    "image", ["example.invalid/skypilot:latest", "x@sha256:abc", IMAGE + "\n"]
)
def test_unpinned_or_malformed_image_is_rejected_without_cluster_call(image):
    calls, run = runner()
    with pytest.raises(ValueError):
        module.update("skypilot", image, run=run)
    assert not calls


def test_transport_is_updated_in_same_guarded_patch_and_rollback():
    calls, run = runner(fail_rollout=True)
    transport = "example.invalid/api@sha256:" + "b" * 64
    with pytest.raises(subprocess.CalledProcessError):
        module.update("skypilot", IMAGE, run=run, transport_image=transport)
    patch = json.loads(calls[1][calls[1].index("-p") + 1])
    rollback = json.loads(calls[3][calls[3].index("-p") + 1])
    assert patch[-1] == {
        "op": "replace",
        "path": "/spec/template/spec/containers/0/image",
        "value": transport,
    }
    assert rollback[-2]["value"] == transport
    assert rollback[-1]["value"] == "unchanged"


def test_invalid_transport_image_rejected_before_cluster_calls():
    calls, run = runner()
    with pytest.raises(ValueError):
        module.update("skypilot", IMAGE, run=run, transport_image="api:latest")
    assert not calls


def bootstrap_runner(*, conflict=False, image_failure=False, rollout_failure=False):
    calls = []
    config = {
        "metadata": {"uid": "config-uid", "resourceVersion": "8"},
        "data": {
            "bootstrap.py": "old_bootstrap = True\n",
            "sitecustomize.py": "old_guard = True\n",
            "desired-config.yaml": "preserved-provider-config",
            "empty-aws-config": "",
            "skypilot_nebius_guard.py": "preserved-nebius-guard",
        },
    }
    deployment = {
        "metadata": {"generation": 4, "resourceVersion": "12"},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "skypilot-api",
                            "image": "previous",
                            "volumeMounts": [
                                {"name": "config", "mountPath": "/skypilot-bootstrap"}
                            ],
                        }
                    ],
                    "volumes": [
                        {"name": "config", "configMap": {"name": "skypilot-config"}}
                    ],
                }
            }
        },
    }

    live_config = json.loads(json.dumps(config))

    def run(args, **kwargs):
        calls.append(args)
        if conflict and "patch" in args and "configmap/skypilot-config" in args:
            raise subprocess.CalledProcessError(1, args)
        if image_failure and "patch" in args and "deployment/skypilot-api" in args:
            raise subprocess.CalledProcessError(1, args)
        if (
            rollout_failure
            and "rollout" in args
            and sum("rollout" in call for call in calls) == 1
        ):
            raise subprocess.CalledProcessError(1, args)
        if (
            "patch" in args
            and "configmap/skypilot-config" in args
            and "--dry-run=server" not in args
        ):
            for op in json.loads(args[args.index("-p") + 1]):
                if op["op"] == "replace":
                    live_config["data"][op["path"].removeprefix("/data/")] = op["value"]
        value = live_config if "configmap/skypilot-config" in args else deployment
        return subprocess.CompletedProcess(args, 0, json.dumps(value), "")

    return calls, run, config


def bootstrap_files(tmp_path):
    (tmp_path / "skypilot_runtime.py").write_text("new_guard = True\n")
    (tmp_path / "skypilot_bootstrap.py").write_text("new_bootstrap = True\n")
    return tmp_path


@pytest.mark.parametrize("dry_run", [True, False])
def test_bootstrap_update_preserves_configuration_and_guards_original_data(
    tmp_path, dry_run
):
    calls, run, config = bootstrap_runner()
    result = module.update(
        "skypilot",
        IMAGE,
        dry_run=dry_run,
        run=run,
        bootstrap_source=bootstrap_files(tmp_path),
    )
    patches = [call for call in calls if "patch" in call]
    assert len(patches) == 2
    assert "configmap/skypilot-config" in patches[0]
    assert "deployment/skypilot-api" in patches[1]
    assert all(("--dry-run=server" in call) is dry_run for call in patches)
    patch = json.loads(patches[0][patches[0].index("-p") + 1])
    assert patch[:3] == [
        {"op": "test", "path": "/metadata/uid", "value": "config-uid"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "8"},
        {"op": "test", "path": "/data", "value": config["data"]},
    ]
    assert {p["path"] for p in patch if p["op"] == "replace"} == {
        "/data/bootstrap.py",
        "/data/sitecustomize.py",
    }
    assert set(result["bootstrap_sha256"]) == {"bootstrap.py", "sitecustomize.py"}


def test_bootstrap_conflict_prevents_image_update(tmp_path):
    calls, run, _ = bootstrap_runner(conflict=True)
    with pytest.raises(subprocess.CalledProcessError):
        module.update(
            "skypilot", IMAGE, run=run, bootstrap_source=bootstrap_files(tmp_path)
        )
    assert not any(
        "patch" in call and "deployment/skypilot-api" in call for call in calls
    )


def test_bootstrap_rejects_source_only_change_without_restart(tmp_path):
    calls, run, _ = bootstrap_runner()

    def existing_image(args, **kwargs):
        result = run(args, **kwargs)
        if "get" in args and "deployment/skypilot-api" in args:
            value = json.loads(result.stdout)
            value["spec"]["template"]["spec"]["containers"][0]["image"] = IMAGE
            result.stdout = json.dumps(value)
        return result

    with pytest.raises(ValueError, match="new qualified"):
        module.update(
            "skypilot",
            IMAGE,
            run=existing_image,
            bootstrap_source=bootstrap_files(tmp_path),
        )
    assert not any("patch" in call for call in calls)


@pytest.mark.parametrize("failure", ["image_failure", "rollout_failure"])
def test_failed_image_update_retains_only_reviewed_bootstrap_source(tmp_path, failure):
    calls, run, original = bootstrap_runner(**{failure: True})
    with pytest.raises(subprocess.CalledProcessError):
        module.update(
            "skypilot", IMAGE, run=run, bootstrap_source=bootstrap_files(tmp_path)
        )
    source_patches = [
        call
        for call in calls
        if "patch" in call and "configmap/skypilot-config" in call
    ]
    assert len(source_patches) == 1
    after = json.loads(run(["get", "configmap/skypilot-config"]).stdout)["data"]
    assert after == {
        **original["data"],
        "bootstrap.py": "new_bootstrap = True\n",
        "sitecustomize.py": "new_guard = True\n",
    }
    image_patches = [
        call for call in calls if "patch" in call and "deployment/skypilot-api" in call
    ]
    assert len(image_patches) == (2 if failure == "rollout_failure" else 1)
    if failure == "rollout_failure":
        rollback = json.loads(image_patches[-1][image_patches[-1].index("-p") + 1])
        assert rollback[-1]["value"] == "previous"


def test_concurrent_bootstrap_change_cannot_report_success(tmp_path):
    calls, run, _ = bootstrap_runner()

    def changed_source(args, **kwargs):
        result = run(args, **kwargs)
        if (
            "get" in args
            and "configmap/skypilot-config" in args
            and sum(
                "get" in call and "configmap/skypilot-config" in call for call in calls
            )
            == 2
        ):
            data = json.loads(result.stdout)
            data["data"]["sitecustomize.py"] = "different source"
            result.stdout = json.dumps(data)
        return result

    with pytest.raises(RuntimeError, match="changed during rollout"):
        module.update(
            "skypilot",
            IMAGE,
            run=changed_source,
            bootstrap_source=bootstrap_files(tmp_path),
        )


def test_nebius_guard_updates_with_transport_rollout_preserving_sky_image(tmp_path):
    calls, run, original = bootstrap_runner()
    (tmp_path / "skypilot_runtime.py").write_text(original["data"]["sitecustomize.py"])
    (tmp_path / "skypilot_bootstrap.py").write_text(original["data"]["bootstrap.py"])
    guard = tmp_path / "skypilot_nebius_guard.py"
    guard.write_text("new_nebius_guard = True\n")

    def current_image(args, **kwargs):
        result = run(args, **kwargs)
        if "configmap/skypilot-config" not in args:
            value = json.loads(result.stdout)
            value["spec"]["template"]["spec"]["containers"][0]["image"] = IMAGE
            value["spec"]["template"]["spec"]["containers"].append(
                {"name": "authenticated-transport", "image": "old-transport"}
            )
            result.stdout = json.dumps(value)
        return result

    result = module.update(
        "skypilot",
        IMAGE,
        run=current_image,
        transport_image="example.invalid/api@sha256:" + "b" * 64,
        bootstrap_source=tmp_path,
        nebius_guard_source=guard,
    )
    assert result["rollout_verified"] and result["previous_image"] == IMAGE
    source_patch = next(
        call
        for call in calls
        if "patch" in call and "configmap/skypilot-config" in call
    )
    changes = [
        op
        for op in json.loads(source_patch[source_patch.index("-p") + 1])
        if op["op"] != "test"
    ]
    assert changes == [
        {
            "op": "replace",
            "path": "/data/skypilot_nebius_guard.py",
            "value": guard.read_text(),
        }
    ]
    assert set(result["bootstrap_sha256"]) == {
        "bootstrap.py",
        "sitecustomize.py",
        "skypilot_nebius_guard.py",
    }
