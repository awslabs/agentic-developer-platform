# The Gateway deployment identity verifies Context and parser isolation before
# declaring engines. It needs observation, not Context deployment authority.
# Its dedicated EKS group is assigned by platform/automation-infra only when
# Context deployment is enabled. These grants are prepared with the parser;
# they do not activate engines or alter the recovery allowance.
locals {
  context_release_observer_group = "adp:${var.environment}:context-release-observer"
  context_release_observer_roles = {
    context = {
      namespace = "agent-context"
      rules = [
        { api_groups = ["apps"], resources = ["deployments"], verbs = ["get"], resource_names = ["context-mcp", "zoekt-webserver", "litellm-proxy", "deepwiki"] },
        { api_groups = [""], resources = ["pods"], verbs = ["list"], resource_names = [] },
        { api_groups = [""], resources = ["configmaps"], verbs = ["get"], resource_names = ["litellm-config", "deepwiki-config"] },
        { api_groups = ["batch"], resources = ["cronjobs"], verbs = ["get"], resource_names = ["ingestion-refresh"] },
        { api_groups = ["keda.sh"], resources = ["scaledjobs"], verbs = ["get"], resource_names = ["ingestion-worker"] },
      ]
    }
    parser = {
      namespace = "agent-context-parser"
      # Listing is necessary to reject unexpected policies that would weaken
      # default-deny; reading only the expected deny-all object is insufficient.
      rules = [
        { api_groups = ["networking.k8s.io"], resources = ["networkpolicies"], verbs = ["list"], resource_names = [] },
      ]
    }
    kubernetes = {
      namespace = "default"
      rules = [
        { api_groups = [""], resources = ["services"], verbs = ["get"], resource_names = ["kubernetes"] },
      ]
    }
  }
}

resource "kubernetes_role_v1" "context_release_observer" {
  for_each = var.product_structure_parser_prepared ? local.context_release_observer_roles : {}
  metadata {
    name      = "product-context-release-observer"
    namespace = each.value.namespace
  }
  dynamic "rule" {
    for_each = each.value.rules
    content {
      api_groups     = rule.value.api_groups
      resources      = rule.value.resources
      verbs          = rule.value.verbs
      resource_names = rule.value.resource_names
    }
  }
  depends_on = [kubernetes_namespace_v1.product_parser]
}

resource "kubernetes_role_binding_v1" "context_release_observer" {
  for_each = var.product_structure_parser_prepared ? local.context_release_observer_roles : {}
  metadata {
    name      = "product-context-release-observer"
    namespace = each.value.namespace
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.context_release_observer[each.key].metadata[0].name
  }
  subject {
    kind = "Group"
    # Groups are cluster identities; avoid the provider's ServiceAccount default.
    namespace = ""
    name      = local.context_release_observer_group
    api_group = "rbac.authorization.k8s.io"
  }
}

resource "kubernetes_cluster_role_v1" "context_release_observer" {
  count = var.product_structure_parser_prepared ? 1 : 0
  metadata {
    name = "product-context-release-observer"
  }
  rule {
    api_groups     = ["karpenter.sh"]
    resources      = ["nodepools"]
    resource_names = ["adp-${var.environment}-agent-context-parser"]
    verbs          = ["get"]
  }
  rule {
    api_groups     = ["eks.amazonaws.com"]
    resources      = ["nodeclasses"]
    resource_names = ["adp-${var.environment}-agent-context-parser"]
    verbs          = ["get"]
  }
}

resource "kubernetes_cluster_role_binding_v1" "context_release_observer" {
  count = var.product_structure_parser_prepared ? 1 : 0
  metadata {
    name = "product-context-release-observer"
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = kubernetes_cluster_role_v1.context_release_observer[0].metadata[0].name
  }
  subject {
    kind = "Group"
    # Groups are cluster identities; avoid the provider's ServiceAccount default.
    namespace = ""
    name      = local.context_release_observer_group
    api_group = "rbac.authorization.k8s.io"
  }
}
