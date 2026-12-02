import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from datetime import datetime, timezone

import pytest

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
spec = importlib.util.spec_from_file_location("cluster_access", HERE / "access.py")
access = importlib.util.module_from_spec(spec)
spec.loader.exec_module(access)


def test_namespace_reader_cannot_become_cluster_wide_or_mutate_workloads():
    objects = access.manifests("models", "adp-superplane-registration-example")
    cluster = next(x for x in objects if x["kind"] == "ClusterRole")
    assert cluster["rules"] == [
        {
            "apiGroups": [""],
            "resources": ["namespaces"],
            "resourceNames": ["models"],
            "verbs": ["get"],
        }
    ]
    role = next(x for x in objects if x["kind"] == "Role")
    assert role["metadata"]["namespace"] == "models"
    assert {r for rule in role["rules"] for r in rule["resources"]} == {
        "pods",
        "pods/log",
    }
    assert {v for rule in role["rules"] for v in rule["verbs"]} <= {
        "get",
        "list",
        "watch",
    }
    for binding in (x for x in objects if x["kind"].endswith("Binding")):
        assert binding["subjects"] == [
            {
                "kind": "Group",
                "name": "adp-superplane-registration-example",
                "apiGroup": "rbac.authorization.k8s.io",
            }
        ]
        assert binding["roleRef"]["name"] != "cluster-admin"


def test_same_product_role_can_register_multiple_namespaces_without_overwriting():
    a = access.manifests("models-a", "adp-superplane-registration-example")
    b = access.manifests("models-b", "adp-superplane-registration-example")
    assert {x["metadata"]["name"] for x in a}.isdisjoint(
        {x["metadata"]["name"] for x in b}
    )
    assert a[2]["subjects"] == b[2]["subjects"]


@pytest.mark.parametrize(
    "namespace", ["default", "kube-system", "kube-public", "*", "A", "../models", None]
)
def test_config_refuses_system_or_invalid_namespaces(tmp_path, namespace):
    value = json.loads((HERE / "access.example.json").read_text())
    value["namespace"] = namespace
    path = tmp_path / "config.json"
    path.write_text(json.dumps(value))
    with pytest.raises(access.Refused):
        access.access_config(path, "444455556666")


@pytest.mark.parametrize("actions", [["update"], ["delete"], ["delete", "create"]])
def test_plan_never_replaces_or_rewrites_an_existing_access_entry(actions):
    with pytest.raises(access.Refused):
        access.checked_plan(
            {
                "resource_changes": [
                    {
                        "address": "aws_eks_access_entry.product",
                        "change": {"actions": actions},
                    }
                ]
            }
        )


def test_plan_cannot_add_administrator_policy():
    with pytest.raises(access.Refused):
        access.checked_plan(
            {
                "resource_changes": [
                    {
                        "address": "aws_eks_access_policy_association.admin",
                        "change": {"actions": ["create"]},
                    }
                ]
            }
        )


def make_access(tmp_path):
    config = json.loads((HERE / "config.example.json").read_text())
    value = json.loads((HERE / "access.example.json").read_text())
    return access.Access(SimpleNamespace(root=tmp_path, c=config), value)


def test_no_kubernetes_authority_stops_before_any_apply(tmp_path, monkeypatch):
    installer = make_access(tmp_path)
    monkeypatch.setattr(
        installer, "kubectl", lambda *a, **k: SimpleNamespace(returncode=1, stdout="")
    )
    with pytest.raises(access.Refused, match="Operator cannot read"):
        installer.preflight_kubernetes("owner")


def test_foreign_rbac_is_not_adopted(tmp_path, monkeypatch):
    installer = make_access(tmp_path)
    responses = iter(
        [
            SimpleNamespace(
                returncode=0, stdout='{"metadata":{"name":"adp-superplane"}}'
            ),
            SimpleNamespace(
                returncode=0,
                stdout='{"metadata":{"labels":{"app.kubernetes.io/managed-by":"someone-else"}}}',
            ),
        ]
    )
    monkeypatch.setattr(installer, "kubectl", lambda *a, **k: next(responses))
    with pytest.raises(access.Refused, match="owned by another"):
        installer.preflight_kubernetes("owner")


def test_existing_namespace_is_not_claimed(tmp_path, monkeypatch):
    installer = make_access(tmp_path)
    calls = []

    def kubectl(*args, **kwargs):
        calls.append(args)
        return SimpleNamespace(
            returncode=0,
            stdout='{"metadata":{"name":"adp-superplane"}}'
            if args[2] == "namespace"
            else "",
        )

    monkeypatch.setattr(installer, "kubectl", kubectl)
    assert installer.preflight_kubernetes("owner") is True
    assert all(call[1] == "get" for call in calls)


def test_product_kubeconfig_never_uses_operator_role(tmp_path):
    installer = make_access(tmp_path)
    installer.link.target_profile = "superplane-target"
    installer.a["operator_role_arn"] = "arn:aws:iam::444455556666:role/owner"
    installer.a["kubernetes_operator_profile"] = "existing-kubernetes-admin"
    cluster = {
        "name": "example-target",
        "endpoint": "https://cluster.example.com",
        "certificateAuthority": {"data": "CA"},
    }
    path = installer.kubeconfig(cluster, product=True)
    credential = json.loads(path.read_text())["users"][0]["user"]
    assert set(credential) == {"exec"}
    assert "superplane-target" in credential["exec"]["args"]
    assert "--role-arn" not in credential["exec"]["args"]
    assert "existing-kubernetes-admin" not in credential["exec"]["args"]
    assert path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("separate", [False, True])
def test_kubernetes_operator_can_use_existing_cross_account_access(tmp_path, separate):
    installer = make_access(tmp_path)
    role = "arn:aws:iam::444455556666:role/aws-owner"
    installer.a["operator_role_arn"] = role
    if separate:
        installer.a["kubernetes_operator_profile"] = "existing-kubernetes-admin"
    cluster = {
        "name": "example-target",
        "endpoint": "https://cluster.example.com",
        "certificateAuthority": {"data": "CA"},
    }
    path = installer.kubeconfig(cluster)
    args = json.loads(path.read_text())["users"][0]["user"]["exec"]["args"]
    if separate:
        assert args[args.index("--profile") + 1] == "existing-kubernetes-admin"
        assert "--role-arn" not in args
    else:
        assert args[args.index("--profile") + 1] == installer.a["operator_profile"]
        assert args[args.index("--role-arn") + 1] == role


@pytest.mark.parametrize("profile", [None, "", "  ", 42])
def test_invalid_kubernetes_operator_profile_is_refused(tmp_path, profile):
    value = json.loads((HERE / "access.example.json").read_text())
    value["kubernetes_operator_profile"] = profile
    path = tmp_path / "config.json"
    path.write_text(json.dumps(value))
    with pytest.raises(access.Refused, match="Kubernetes operator profile"):
        access.access_config(path, "444455556666")


def test_cluster_binding_matches_sdk_and_cli_timestamps():
    cluster = {
        "arn": "cluster",
        "endpoint": "https://cluster.example.com",
        "certificateAuthority": {"data": "CA"},
        "createdAt": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    assert access.cluster_binding(cluster) == access.cluster_binding(
        {**cluster, "createdAt": "2026-01-01T00:00:00+00:00"}
    )


def test_failed_owner_preflight_prevents_aws_grant(tmp_path, monkeypatch):
    installer = make_access(tmp_path)
    for name in (
        "main.tf",
        "inputs.tfvars.json",
        "backend.json",
        ".terraform.lock.hcl",
        "reviewed.tfplan",
    ):
        (installer.directory / name).write_text("test")
    binding = {"test": True}
    access.write_json(
        installer.receipt,
        {
            "binding": binding,
            "files": access.source_digest(installer.directory),
            "plan_sha256": access.hashlib.sha256(b"test").hexdigest(),
        },
    )
    installer.link.verify_state_bucket = lambda: None
    installer.link.tf = lambda *args, **kwargs: pytest.fail(
        "AWS mutation before owner preflight"
    )
    monkeypatch.setattr(installer, "owner", lambda: (None, {}, "role-id"))
    monkeypatch.setattr(installer, "binding", lambda *args: binding)
    monkeypatch.setattr(installer, "kubeconfig", lambda *args: "owner")

    def refuse(*args):
        raise access.Refused("missing owner access")

    monkeypatch.setattr(installer, "preflight_kubernetes", refuse)
    with pytest.raises(access.Refused, match="missing owner access"):
        installer.apply()


def test_missing_namespace_requires_explicit_creation(tmp_path, monkeypatch):
    installer = make_access(tmp_path)
    installer.a["create_namespace"] = False
    monkeypatch.setattr(
        installer,
        "kubectl",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=""),
    )
    with pytest.raises(access.Refused, match="Namespace is absent"):
        installer.preflight_kubernetes("owner")
