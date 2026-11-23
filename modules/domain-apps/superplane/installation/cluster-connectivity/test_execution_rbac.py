import pytest
from execution_rbac import manifests

GROUP = "adp-superplane-registration-" + "a" * 20


def test_batch_grants_match_execution_and_foreign_workload_cleanup_boundary():
    docs = manifests("models", GROUP)
    assert len(docs) == 4
    roles = [d for d in docs if d["kind"] in {"Role", "ClusterRole"}]
    assert {d["metadata"].get("namespace") for d in roles} == {
        "models",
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
    cluster = next(d for d in roles if d["kind"] == "ClusterRole")
    assert {tuple(r["resources"]): set(r["verbs"]) for r in cluster["rules"]} == {
        ("nodes",): {"get", "list", "patch", "delete"},
        ("pods",): {"list"},
        ("daemonsets",): {"get"},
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


def allows(docs, resource, verb, *, namespace=None, name=None):
    """Evaluate the rendered resource scope, including named subresources."""
    return any(
        resource in rule["resources"]
        and verb in rule["verbs"]
        and ("resourceNames" not in rule or name in rule["resourceNames"])
        for doc in docs
        if doc["kind"] in {"Role", "ClusterRole"}
        and (doc["kind"] == "ClusterRole" or doc["metadata"]["namespace"] == namespace)
        for rule in doc["rules"]
    )


def test_hybrid_approves_only_serving_signer_and_executes_only_in_workspace():
    docs = manifests("models", GROUP, profile="hybrid")
    assert allows(docs, "pods/exec", "create", namespace="models")
    assert not allows(docs, "pods/exec", "create", namespace="kube-system")
    assert not allows(docs, "pods/exec", "get", namespace="models")
    assert allows(docs, "certificatesigningrequests", "list")
    assert allows(docs, "certificatesigningrequests", "get", name="csr-node")
    assert allows(
        docs, "certificatesigningrequests/approval", "update", name="csr-node"
    )
    assert allows(docs, "signers", "approve", name="kubernetes.io/kubelet-serving")
    assert not allows(
        docs, "signers", "approve", name="kubernetes.io/kube-apiserver-client"
    )
    for resource in (
        "secrets",
        "roles",
        "rolebindings",
        "serviceaccounts/token",
        "daemonsets",
    ):
        assert not allows(docs, resource, "create", namespace="models")
    assert not allows(docs, "certificatesigningrequests", "create")
    assert not allows(docs, "certificatesigningrequests", "delete", name="csr-node")


def test_approval_requires_exact_verified_csr_and_kubelet_serving_signer():
    docs = manifests(
        "models", GROUP, profile="hybrid", csr_names=["csr-node-b", "csr-node-a"]
    )
    for verb in ("patch", "update"):
        assert allows(
            docs, "certificatesigningrequests/approval", verb, name="csr-node-a"
        )
        assert allows(
            docs, "certificatesigningrequests/approval", verb, name="csr-node-b"
        )
        assert not allows(
            docs, "certificatesigningrequests/approval", verb, name="csr-foreign"
        )
        assert not allows(docs, "certificatesigningrequests/approval", verb)
    assert allows(docs, "signers", "approve", name="kubernetes.io/kubelet-serving")
    assert not allows(
        docs, "signers", "approve", name="kubernetes.io/kube-apiserver-client"
    )
    assert not allows(
        docs, "certificatesigningrequests/status", "update", name="csr-node-a"
    )
    for doc in docs:
        for rule in doc.get("rules", []):
            assert "*" not in sum(rule.values(), [])
    # Same RBAC objects are reconciled; named mode narrows repeatable approvals.
    bare = manifests("models", GROUP, profile="hybrid")
    batch = manifests("models", GROUP)
    assert [(d["kind"], d["metadata"]) for d in docs] == [
        (d["kind"], d["metadata"]) for d in bare
    ]
    assert [(d["kind"], d["metadata"]) for d in docs] == [
        (d["kind"], d["metadata"]) for d in batch
    ]
    assert allows(
        bare, "certificatesigningrequests/approval", "update", name="csr-node-a"
    )
    assert not allows(batch, "pods/exec", "create", namespace="models")


@pytest.mark.parametrize(
    "options",
    [
        {"profile": "admin"},
        {"csr_names": ["csr-node"]},
        {"profile": "hybrid", "csr_names": ["*"]},
        {"profile": "hybrid", "csr_names": ["../csr-node"]},
        {"profile": "hybrid", "csr_names": [""]},
        {"profile": "hybrid", "csr_names": ["a" * 254]},
        {"profile": "hybrid", "csr_names": [1]},
    ],
)
def test_rejects_implicit_approval_and_nonliteral_csr_names(options):
    with pytest.raises(ValueError):
        manifests("models", GROUP, **options)
