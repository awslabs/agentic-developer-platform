"""Context release verification must not gain deployment or secret authority."""

import json
from pathlib import Path

import hcl2
import pytest


def normalized_hcl(value):
    """Accept both literal-preserving and older python-hcl2 serialization."""
    if isinstance(value, dict):
        return {
            normalized_hcl(key): normalized_hcl(item)
            for key, item in value.items()
            if not key.startswith("__")
        }
    if isinstance(value, list):
        return [normalized_hcl(item) for item in value]
    if isinstance(value, str) and value.startswith('"') and value.endswith('"'):
        return json.loads(value)
    return value


ROOT = Path(__file__).resolve().parents[3]
with (ROOT / "modules/agent-context/terraform/release-observer.tf").open() as source:
    DOCUMENT = normalized_hcl(hcl2.load(source))
ROLES = DOCUMENT["locals"][0]["context_release_observer_roles"]
RESOURCES = {
    kind: body["context_release_observer"]
    for resource in DOCUMENT["resource"]
    for kind, body in resource.items()
}


def allows(namespace, group, resource, verb, name=""):
    rules = (
        [
            rule
            for role in ROLES.values()
            if role["namespace"] == namespace
            for rule in role["rules"]
        ]
        if namespace
        else RESOURCES["kubernetes_cluster_role_v1"]["rule"]
    )
    return any(
        group in rule["api_groups"]
        and resource in rule["resources"]
        and verb in rule["verbs"]
        and (not rule["resource_names"] or name in rule["resource_names"])
        for rule in rules
    )


@pytest.mark.parametrize(
    "namespace,group,resource,verb,name",
    [
        ("agent-context-parser", "networking.k8s.io", "networkpolicies", "list", ""),
        ("default", "", "services", "get", "kubernetes"),
        ("agent-context", "apps", "deployments", "get", "context-mcp"),
        ("agent-context", "apps", "deployments", "get", "litellm-proxy"),
        ("agent-context", "apps", "deployments", "get", "deepwiki"),
        ("agent-context", "apps", "deployments", "get", "zoekt-webserver"),
        ("agent-context", "", "pods", "list", ""),
        ("agent-context", "", "configmaps", "get", "litellm-config"),
        ("agent-context", "", "configmaps", "get", "deepwiki-config"),
        ("agent-context", "batch", "cronjobs", "get", "ingestion-refresh"),
        ("agent-context", "keda.sh", "scaledjobs", "get", "ingestion-worker"),
        ("", "karpenter.sh", "nodepools", "get", "adp-${var.environment}-agent-context-parser"),
        (
            "",
            "eks.amazonaws.com",
            "nodeclasses",
            "get",
            "adp-${var.environment}-agent-context-parser",
        ),
    ],
)
def test_verifier_reads_are_authorized(namespace, group, resource, verb, name):
    assert allows(namespace, group, resource, verb, name)


@pytest.mark.parametrize(
    "namespace,group,resource,verb,name",
    [
        ("agent-context-parser", "networking.k8s.io", "networkpolicies", "delete", "deny-all"),
        ("agent-context-parser", "batch", "jobs", "create", "parser-job"),
        ("agent-context", "", "secrets", "get", "anything"),
        ("agent-context", "", "pods/exec", "create", "context-mcp"),
        ("agent-context", "", "pods/log", "get", "context-mcp"),
        ("agent-context", "apps", "deployments", "patch", "context-mcp"),
        ("agent-context", "apps", "deployments", "get", "unrelated"),
        ("agent-context", "", "configmaps", "get", "unrelated"),
        ("default", "", "services", "get", "unrelated"),
        ("adp-agents", "", "pods", "list", ""),
        ("", "karpenter.sh", "nodepools", "list", ""),
        ("", "eks.amazonaws.com", "nodeclasses", "get", "unrelated"),
        ("", "", "nodes", "list", ""),
    ],
)
def test_unrelated_and_mutating_access_is_denied(namespace, group, resource, verb, name):
    assert not allows(namespace, group, resource, verb, name)


def test_bindings_use_only_the_dedicated_group_and_parser_opt_in():
    group = DOCUMENT["locals"][0]["context_release_observer_group"]
    assert group == "adp:${var.environment}:context-release-observer"
    for resource in RESOURCES.values():
        assert "product_structure_parser_prepared" in resource.get(
            "count", resource.get("for_each", "")
        )
    for kind in ("kubernetes_role_binding_v1", "kubernetes_cluster_role_binding_v1"):
        assert RESOURCES[kind]["subject"] == [
            {
                "kind": "Group",
                "namespace": "",
                "name": "${local.context_release_observer_group}",
                "api_group": "rbac.authorization.k8s.io",
            }
        ]
    source = ROOT / "platform/automation-infra/gateway-backend-deployment.tf"
    with source.open() as stream:
        automation = normalized_hcl(hcl2.load(stream))
    entry = next(
        r["aws_eks_access_entry"]["gateway_backend"]
        for r in automation["resource"]
        if "aws_eks_access_entry" in r
    )
    assert (
        entry["kubernetes_groups"]
        == '${var.enable_context_deployment ? ["adp:${var.environment}:context-release-observer"] : []}'
    )
