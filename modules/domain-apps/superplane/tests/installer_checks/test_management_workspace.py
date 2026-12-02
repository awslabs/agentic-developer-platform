"""The opt-in management adapter preserves credential and role separation."""

from copy import deepcopy

import pytest

from installation.config import Refusal
from installation.credential_controller import registration_job
from installation.management_workspace import actor_roles, iam_statements, project
from installation.producer_role import documents, expected_arn

from .test_credential_controller import installation


def configured(environment, release):
    env, lock = installation(environment, release)
    authority = env["credential_controller"]["authorities"][0]["document"]
    authority["target"] = deepcopy(authority["management_target"])
    env["direct_execution"] = True
    env["api_producer_role"] = {"api_id": "abcdefghij", "stage": "dev"}
    env["management_workspace"] = {
        "version": 1,
        "bootstrap_role_arn": expected_arn(env),
        "bootstrap_role_id": "AROA" + "B" * 17,
        "cluster_id": authority["cluster_id"],
    }
    docs = [
        {
            "kind": "ServiceAccount",
            "metadata": {
                "name": "superplane-api",
                "annotations": {"eks.amazonaws.com/role-arn": expected_arn(env)},
            },
        }
    ]
    pod = {
        "containers": [
            {"name": "superplane-api", "env": [], "volumeMounts": []},
            {"name": "sidecar", "env": [], "volumeMounts": []},
        ],
        "volumes": [],
    }
    return env, lock, authority, docs, pod


def test_exact_issuer_grants_api_mount_and_existing_registration_job(
    environment, release
):
    env, lock, authority, docs, pod = configured(environment, release)
    project(env, docs, pod)
    assert pod["containers"][1]["volumeMounts"] == []
    projection = next(v for v in pod["volumes"] if v["name"] == "management-members")
    assert (
        projection["secret"]["secretName"] == authority["projection"]["mutator_secret"]
    )
    binding = next(d for d in docs if d["kind"] == "ClusterRoleBinding")
    assert binding["subjects"] == [
        {
            "kind": "Group",
            "apiGroup": "rbac.authorization.k8s.io",
            "name": authority["issuer"]["group"],
        }
    ]
    rules = next(d for d in docs if d["kind"] == "ClusterRole")["rules"]
    assert rules[0] == {
        "apiGroups": [""],
        "resources": ["nodes"],
        "verbs": ["get", "patch", "delete"],
    }
    assert rules[-1]["resourceNames"] == ["kubernetes.io/kubelet-serving"]
    assert registration_job(env, lock, "test")["spec"]["template"]["spec"][
        "containers"
    ][0]["args"] == ["--register-management"]
    _, policy = documents(env, "https://oidc.example.test")
    assert policy["Statement"][-2:] == iam_statements(env)
    assert policy["Statement"][-2]["Resource"] == actor_roles(env)
    assert policy["Statement"][-1]["Resource"] == [expected_arn(env)]


@pytest.mark.parametrize("change", ["foreign-cluster", "foreign-api", "not-direct"])
def test_management_installation_refuses_mismatched_authority(
    environment, release, change
):
    env, _, authority, docs, pod = configured(environment, release)
    if change == "foreign-cluster":
        authority["target"]["endpoint"] = "https://other.example.test"
    elif change == "foreign-api":
        env["management_workspace"]["bootstrap_role_arn"] = (
            "arn:aws:iam::123456789012:role/other"
        )
    else:
        env["direct_execution"] = False
    with pytest.raises(Refusal):
        project(env, docs, pod)


def test_installer_routes_match_maintained_terraform(environment, release):
    import re
    from installation.config import MODULE
    from installation.api_adapters import verify_role

    env, _, _, _, _ = configured(environment, release)
    env["api_adapters"] = {
        "dispatcher": {
            "role_arn": expected_arn(env),
            "region": env["region"],
            "api_id": "abcdefghij",
            "stage": "dev",
        }
    }
    oidc = "https://oidc.example.test"
    trust, policy = documents(env, oidc)
    verify_role(
        env,
        {"Arn": expected_arn(env), "AssumeRolePolicyDocument": trust},
        [policy],
        oidc,
    )
    source = (MODULE / "infra/control-plane/api_producer.tf").read_text()
    loop = re.search(r"for route in \[(.*?)\]", source).group(1)
    routes = {
        "controller-execution/" + route for route in re.findall(r'"([a-z/-]+)"', loop)
    }
    routes.update(re.findall(r'/POST/internal/v1/([^"$]+)"', source))
    assert {
        r.split("/internal/v1/", 1)[1] for r in policy["Statement"][0]["Resource"]
    } == routes


@pytest.mark.parametrize("enabled", [True, False])
def test_foundations_apply_only_opted_in_management_node_grants(
    environment, release, enabled
):
    from types import SimpleNamespace
    from installation.runner import Installer

    env, _, _, docs, pod = configured(environment, release)
    project(env, docs, pod)
    docs.append(
        {"kind": "ClusterRole", "metadata": {"name": "unrelated-platform-role"}}
    )
    if not enabled:
        env.pop("management_workspace")
    captured = []

    class ReachedSecretPhase(Exception):
        pass

    def apply(objects):
        captured.extend(objects)
        raise ReachedSecretPhase()

    installer = SimpleNamespace(env=env, docs=docs, apply=apply)
    with pytest.raises(ReachedSecretPhase):
        Installer.foundations(installer)
    grants = [
        (d["kind"], d["metadata"]["name"])
        for d in captured
        if d["kind"].startswith("ClusterRole")
    ]
    assert grants == (
        [
            ("ClusterRole", "superplane-management-allocation-nodes"),
            ("ClusterRoleBinding", "superplane-management-allocation-nodes"),
        ]
        if enabled
        else []
    )
