"""Initial enrollment preserves credentials, paused workers and exact ownership."""

import base64
import copy
import json
from types import SimpleNamespace

import pytest

from installation import dedicated_reader_enrollment as enrollment
from installation.config import Refusal, digest, identity
from installation.manifests import render

from .test_dedicated_readers import configured


@pytest.fixture
def selected(environment, release):
    environment.pop("execution")
    configured(environment)
    original = copy.deepcopy(environment)
    original.pop("dedicated_readers")
    docs = {
        d["metadata"]["name"]: d
        for d in render(original, release, control_plane_only=True)
        if d["kind"] == "Deployment"
    }
    before = {
        "api": docs["superplane-api"],
        "skypilot": docs["skypilot-api"],
        "controller": docs["superplane-controller"],
        "worker": {"paused": True},
        "binding": {"unchanged": True},
        "worker_config": {"unchanged": True},
    }
    material = {
        key: key + "-" + "s" * 50
        for key in (
            "monitor-credential",
            "monitor-signing-key",
            "controller-credential",
            "controller-signing-key",
            "skypilot-token",
            "jwt-signing-key",
        )
    }
    grants = [
        {
            "submitter_id": component,
            "credential": material[component + "-credential"],
            "signing_key": material[component + "-signing-key"],
            "workspaces": [],
            "lease_scopes": [component + "/original"],
        }
        for component in ("monitor", "controller")
    ]
    material["submitters"] = json.dumps(grants)
    recovery = {
        "submitter_id": "recovery",
        "credential": "original-recovery",
        "signing_key": "original-recovery-key",
        "workspaces": [],
        "lease_scopes": ["recovery/original"],
    }
    observation = {
        **material,
        "submitters": json.dumps([*grants, recovery]),
        "controller-submitter-id": "controller",
    }
    owner = identity(environment)

    def secret(name, data, namespace=None):
        return {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": name,
                "namespace": namespace or environment["namespace"],
                "uid": name + "-uid",
                "resourceVersion": "1",
                "labels": {"adp.aws-e.io/installation": owner},
            },
            "data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()},
        }

    current = {
        "observation": secret("superplane-observation", observation),
        "api_health": secret(
            "superplane-skypilot-auth", {"token": material["skypilot-token"]}
        ),
        "sky_health": secret(
            "superplane-skypilot-auth",
            {"token": material["skypilot-token"]},
            "skypilot",
        ),
        "projection": secret("superplane-workspace-access", {}),
        "reader_auth": None,
        "workspace_observations": None,
    }
    current["projection"]["metadata"]["uid"] = "projection-uid"
    installer = SimpleNamespace(
        env=environment,
        lock=release,
        network_environment=environment,
        owner=owner,
        release=digest(release),
        receipt={},
        secret_values={},
        secret_versions={},
        verify_deployment_identity=lambda: None,
        existing=lambda _: None,
        save=lambda: None,
    )
    auth = {"credential": "reader-" + "c" * 50, "signing_key": "reader-" + "k" * 50}
    return installer, before, current, material, auth, recovery


def test_projection_preserves_every_old_credential_and_recovery_grant(selected):
    installer, _, current, before, auth, recovery = selected
    original = copy.deepcopy(current)
    workspace = installer.env["workspace_id"]
    after = enrollment.extend_observation(before, [workspace], "h" * 50)
    projected = enrollment.projected_secrets(installer, current, before, after, auth)
    assert current == original
    values = enrollment.secret_values(projected["observation"])
    for key in set(before) - {"submitters"}:
        assert values[key] == before[key]
    grants = json.loads(values["submitters"])
    assert grants[2] == recovery
    assert grants[:2] == json.loads(after["submitters"])
    assert grants[3]["lease_scopes"] == [
        f"workspace_reader/{installer.env['org_id']}/{workspace}"
    ]
    assert grants[3]["workspaces"] == []
    assert projected["projection"] == original["projection"]
    assert enrollment.secret_values(projected["api_health"]) == {
        "token": before["skypilot-token"],
        "health-token": "h" * 50,
    }
    assert enrollment.secret_values(projected["workspace_observations"]) == {
        workspace + ".credential": before["controller-credential"],
        workspace + ".signing-key": before["controller-signing-key"],
    }


@pytest.mark.parametrize(
    "failure",
    ["remove-workspace", "rotate-health", "source-mismatch", "reader-collision"],
)
def test_projection_refuses_scope_loss_rotation_or_competing_credentials(
    selected, failure
):
    installer, _, current, before, auth, _ = selected
    if failure == "remove-workspace":
        grants = json.loads(before["submitters"])
        grants[0]["workspaces"] = ["original-other-workspace"]
        before["submitters"] = json.dumps(grants)
    elif failure == "rotate-health":
        before["skypilot-health-token"] = "original-health-" + "x" * 50
    elif failure == "source-mismatch":
        current["observation"]["data"]["jwt-signing-key"] = base64.b64encode(
            b"changed"
        ).decode()
    else:
        auth["credential"] = before["controller-credential"]
    with pytest.raises(Refusal):
        after = enrollment.extend_observation(
            before, [installer.env["workspace_id"]], "h" * 50
        )
        enrollment.projected_secrets(installer, current, before, after, auth)


def test_runtime_delta_contains_only_health_config_and_qualified_proxy_image(selected):
    installer, before, *_ = selected
    original = copy.deepcopy(before)
    after = enrollment.runtime_target(installer, before)
    assert before == original
    for name in ("worker", "binding", "worker_config", "controller"):
        assert after[name] == before[name]
    for name, primary_name in (
        ("api", "superplane-api"),
        ("skypilot", "authenticated-transport"),
    ):
        old = enrollment.container(
            before[name]["spec"]["template"]["spec"], primary_name
        )
        new = enrollment.container(
            after[name]["spec"]["template"]["spec"], primary_name
        )
        assert new["env"][: len(old["env"])] == old["env"]
        assert all(new[k] == old[k] for k in old if k not in {"env", "image"})
    with pytest.raises(Refusal):
        enrollment.runtime_target(installer, after)


def test_plan_has_no_secret_bytes_and_tampered_worker_is_rejected(
    selected, monkeypatch
):
    installer, before, current, material, auth, _ = selected
    monkeypatch.setattr(enrollment, "snapshots", lambda _: (before, current))

    def source(_, name, version=None):
        value = material if name == installer.env["secrets"]["observation"] else auth
        return value, {
            "name": name,
            "arn": "arn:" + name,
            "version_id": "version",
            "sha256": digest(value),
        }

    monkeypatch.setattr(enrollment, "source", source)
    monkeypatch.setattr(
        enrollment,
        "load_material",
        lambda i: i.secret_versions.update(dedicated_reader_auth="version"),
    )
    monkeypatch.setattr(
        enrollment, "runtime_digests", lambda _, image: [image.rsplit("@", 1)[-1]]
    )
    value = enrollment.plan(installer, "a" * 64, "b" * 64)
    enrollment.reviewed(installer, value, digest(value))
    serialized = json.dumps(value)
    assert all(
        secret not in serialized
        for key, secret in material.items()
        if key != "submitters"
    )
    assert all(secret not in serialized for secret in auth.values())
    altered = copy.deepcopy(value)
    altered["after"]["worker"]["paused"] = False
    with pytest.raises(Refusal):
        enrollment.reviewed(installer, altered, digest(altered))


def test_source_publication_stages_then_compare_and_swaps_current(
    selected, monkeypatch
):
    installer, _, _, before, _, _ = selected
    after = enrollment.extend_observation(
        before, [installer.env["workspace_id"]], "h" * 50
    )
    value = {
        "source_change": True,
        "source": {"arn": "original-arn", "name": "original", "version_id": "old"},
        "source_version_id": "new",
    }
    installer.receipt[enrollment.KEY] = {}
    calls = []
    installer.aws = lambda *args, **kwargs: calls.append((args, kwargs))
    monkeypatch.setattr(enrollment, "require_lock", lambda _: None)
    monkeypatch.setattr(enrollment, "source", lambda *_: (after, {"version_id": "new"}))
    assert enrollment.publish_source(installer, value, before, after) == after
    staged = json.loads(calls[0][1]["data"])
    assert staged["VersionStages"] == ["reader-enrollment-new"]
    assert "AWSCURRENT" not in staged["VersionStages"]
    assert json.loads(staged["SecretString"]) == after
    assert calls[1][0][-4:] == (
        "--move-to-version-id",
        "new",
        "--remove-from-version-id",
        "old",
    )
    assert "h" * 50 not in json.dumps(installer.receipt)


def test_failed_source_promotion_does_not_acknowledge_or_replay(selected, monkeypatch):
    installer, _, _, before, _, _ = selected
    after = enrollment.extend_observation(
        before, [installer.env["workspace_id"]], "h" * 50
    )
    value = {
        "source_change": True,
        "source": {"arn": "original-arn", "name": "original", "version_id": "old"},
        "source_version_id": "new",
    }
    installer.receipt[enrollment.KEY] = {}
    calls = []

    def aws(*args, **kwargs):
        calls.append(args)
        if args[1] == "update-secret-version-stage":
            raise Refusal("current version changed")

    installer.aws = aws
    monkeypatch.setattr(enrollment, "require_lock", lambda _: None)
    with pytest.raises(Refusal):
        enrollment.publish_source(installer, value, before, after)
    assert len(calls) == 2
    assert installer.receipt[enrollment.KEY]["source_state"] == "promotion-pending"
    assert "source_after" not in installer.receipt[enrollment.KEY]


def test_secret_summary_redacts_legacy_client_apply_material(selected):
    _, _, current, *_ = selected
    secret = current["observation"]
    secret["metadata"]["annotations"] = {
        "kubectl.kubernetes.io/last-applied-configuration": "private-legacy-material"
    }
    summarized = enrollment.secret_summary(secret)
    assert "private-legacy-material" not in json.dumps(summarized)
    assert "private-legacy-material" in json.dumps(secret)


def test_source_read_refuses_arn_replacement_before_exposing_material(selected):
    installer, *_ = selected
    installer.json = lambda value: value
    replies = iter(
        [
            {
                "ARN": "original-arn",
                "Tags": [{"Key": "SuperplaneInstallation", "Value": installer.owner}],
            },
            {"ARN": "replacement-arn", "VersionId": "version", "SecretString": "{}"},
        ]
    )
    installer.aws = lambda *_: next(replies)
    with pytest.raises(Refusal, match="replaced"):
        enrollment.source(installer, "selected-source")


def test_preparation_keeps_existing_auth_and_uses_native_projection_helper(
    selected, monkeypatch
):
    installer, _, _, _, auth, _ = selected
    installer.control_plane_only = True
    installer.json = lambda value: value
    calls = []

    def aws(*args, **kwargs):
        calls.append(args)
        assert args[1] == "describe-secret"
        return {
            "ARN": "source-arn",
            "Tags": [{"Key": "SuperplaneInstallation", "Value": installer.owner}],
            "VersionIdsToStages": {"current-version": ["AWSCURRENT"]},
        }

    installer.aws = aws
    monkeypatch.setattr(enrollment, "require_lock", lambda _: None)
    monkeypatch.setattr(enrollment, "objects", lambda _: [])
    monkeypatch.setattr(enrollment, "paused", lambda *_: None)
    monkeypatch.setattr(
        enrollment, "source", lambda *args: (auth, {"version_id": args[-1]})
    )
    monkeypatch.setattr(
        enrollment, "prepare_projection", lambda _: {"uid": "original-projection"}
    )
    result = enrollment.prepare_prerequisites(installer, "a" * 64)
    assert result["auth_source"]["version_id"] == "current-version"
    assert result["projection"]["uid"] == "original-projection"
    assert len(calls) == 1
    assert all(secret not in json.dumps(result) for secret in auth.values())


def test_uncertain_first_auth_write_is_never_regenerated(selected, monkeypatch):
    installer, *_ = selected
    installer.control_plane_only = True
    installer.json = lambda value: value
    writes = []

    def aws(*args, **kwargs):
        if args[1] == "describe-secret":
            return {
                "ARN": "source-arn",
                "Tags": [{"Key": "SuperplaneInstallation", "Value": installer.owner}],
                "VersionIdsToStages": {},
            }
        writes.append(json.loads(kwargs["data"]))
        raise Refusal("uncertain write response")

    installer.aws = aws
    monkeypatch.setattr(enrollment, "require_lock", lambda _: None)
    monkeypatch.setattr(enrollment, "objects", lambda _: [])
    monkeypatch.setattr(enrollment, "paused", lambda *_: None)
    with pytest.raises(Refusal, match="uncertain"):
        enrollment.prepare_prerequisites(installer, "a" * 64)
    with pytest.raises(Refusal, match="never regenerate"):
        enrollment.prepare_prerequisites(installer, "a" * 64)
    assert len(writes) == 1
    assert (
        installer.receipt["reader_prerequisites"]["auth_write_pending"]
        == writes[0]["ClientRequestToken"]
    )
    assert "SecretString" not in json.dumps(installer.receipt)
