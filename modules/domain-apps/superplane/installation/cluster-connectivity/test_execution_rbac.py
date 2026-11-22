import pytest
from execution_rbac import manifests

GROUP = "adp-superplane-registration-" + "a" * 20


def test_batch_grants_match_execution_and_foreign_workload_cleanup_boundary():
    docs = manifests("models", GROUP)
    assert len(docs) == 6
    roles = [d for d in docs if d["kind"] in {"Role", "ClusterRole"}]
    assert {d["metadata"].get("namespace") for d in roles} == {
        "models",
        "kube-system",
        None,
    }
    for d in roles:
        for rule in d["rules"]:
            assert "*" not in sum(rule.values(), [])
            assert not set(rule["resources"]) & {
                "secrets",
                "roles",
                "rolebindings",
                "pods/exec",
                "serviceaccounts/token",
            }
            if d["metadata"].get("namespace") == "kube-system":
                assert rule == {
                    "apiGroups": ["apps"],
                    "resources": ["daemonsets"],
                    "verbs": ["get"],
                }
    cluster = next(d for d in roles if d["kind"] == "ClusterRole")
    assert {tuple(r["resources"]): set(r["verbs"]) for r in cluster["rules"]} == {
        ("nodes",): {"get", "list", "patch", "delete"},
        ("pods",): {"list"},
    }
    for binding in (d for d in docs if d["kind"].endswith("Binding")):
        assert binding["subjects"] == [
            {"kind": "Group", "name": GROUP, "apiGroup": "rbac.authorization.k8s.io"}
        ]
        assert any(
            d["kind"] == binding["roleRef"]["kind"]
            and d["metadata"] == binding["metadata"]
            for d in roles
        )


@pytest.mark.parametrize(
    "namespace,group",
    [
        ("kube-system", GROUP),
        ("default", GROUP),
        ("models", "system:masters"),
        ("../models", GROUP),
    ],
)
def test_refuses_system_namespaces_and_unrelated_groups(namespace, group):
    with pytest.raises(ValueError):
        manifests(namespace, group)
