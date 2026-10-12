# =============================================================================
# Runner RBAC — Namespace-scoped Roles (Issue #1204, synthesis #1200 Section 3)
# =============================================================================
# Replaces cluster-admin with per-namespace Roles that grant only the verbs and
# resources the runner actually uses. Each namespace gets a Role + RoleBinding
# for the runner service account.
#
# Existing `runner-keda-manage` Role in `adp-agents` namespace (in
# modules/agent-factory/webhook-ingress/infra/scaledjob-rbac.tf) is left as-is
# — it's already correct and scoped.
# =============================================================================

# -----------------------------------------------------------------------------
# adp-gateway: deploy lifecycle (manifests, rollouts, migrations, job cleanup)
# -----------------------------------------------------------------------------

resource "kubernetes_role" "runner_deploy_gateway" {
  metadata {
    name      = "adp-runner-deploy"
    namespace = "adp-gateway"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  rule {
    api_groups = ["", "apps", "batch", "networking.k8s.io"]
    resources  = ["deployments", "configmaps", "secrets", "services", "ingresses", "serviceaccounts", "pods", "replicasets", "jobs"]
    verbs      = ["get", "list", "watch", "create", "update", "patch", "delete"]
  }

  rule {
    api_groups = [""]
    resources  = ["pods/exec", "pods/log"]
    verbs      = ["get", "list", "create"]
  }
}

resource "kubernetes_role_binding" "runner_deploy_gateway" {
  metadata {
    name      = "adp-runner-deploy"
    namespace = "adp-gateway"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role.runner_deploy_gateway.metadata[0].name
  }

  subject {
    kind      = "Group"
    name      = "adp:trusted-deployment"
    api_group = "rbac.authorization.k8s.io"
  }
}

# -----------------------------------------------------------------------------
# adp-gateway-evals: throwaway clean-room pods only
# -----------------------------------------------------------------------------
# The namespace is owned here, next to the only RBAC that lives in it, so every
# environment this root is applied to gets it. gateway-deploy.yml deliberately
# skips cluster-scoped manifests ("platform-owned"), so the reference manifest
# modules/gateway/k8s/eval-namespace.yaml was never applied by any pipeline and
# dev lost the namespace (observed absent 2026-10-11, blocking the live
# qualification of flow claude-desktop-6850-v2 / #7349). Labels mirror that
# manifest. The deployment identity's access to this namespace is granted in
# platform/automation-infra (AmazonEKSEditPolicy scoped to it).
resource "kubernetes_namespace" "gateway_evals" {
  metadata {
    name = "adp-gateway-evals"
    labels = {
      "app.kubernetes.io/part-of"                  = "adp"
      "app.kubernetes.io/component"                = "gateway-evals"
      "pod-security.kubernetes.io/enforce"         = "baseline"
      "pod-security.kubernetes.io/enforce-version" = "latest"
      "pod-security.kubernetes.io/warn"            = "restricted"
      "pod-security.kubernetes.io/warn-version"    = "latest"
      "pod-security.kubernetes.io/audit"           = "restricted"
      "pod-security.kubernetes.io/audit-version"   = "latest"
    }
  }
}


resource "kubernetes_role" "runner_gateway_evals" {
  metadata {
    name      = "adp-runner-evals"
    namespace = kubernetes_namespace.gateway_evals.metadata[0].name

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  rule {
    api_groups = [""]
    resources  = ["pods"]
    verbs      = ["get", "list", "watch", "create", "delete"]
  }

  rule {
    api_groups = [""]
    resources  = ["pods/exec", "pods/log"]
    verbs      = ["get", "list", "create"]
  }
}

resource "kubernetes_role_binding" "runner_gateway_evals" {
  metadata {
    name      = "adp-runner-evals"
    namespace = kubernetes_namespace.gateway_evals.metadata[0].name

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role.runner_gateway_evals.metadata[0].name
  }

  subject {
    kind      = "Group"
    name      = "adp:trusted-deployment"
    api_group = "rbac.authorization.k8s.io"
  }
}

# -----------------------------------------------------------------------------
# adp-gateway-agents: KEDA ScaledJob + TriggerAuth + DaemonSet management
# -----------------------------------------------------------------------------

resource "kubernetes_role" "runner_keda_manage_gateway_agents" {
  metadata {
    name      = "adp-runner-keda-manage"
    namespace = kubernetes_namespace.gateway_agents.metadata[0].name

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  rule {
    api_groups = ["keda.sh"]
    resources  = ["scaledjobs", "scaledobjects", "triggerauthentications"]
    verbs      = ["get", "list", "watch", "create", "update", "patch", "delete"]
  }

  rule {
    api_groups = ["", "apps"]
    resources  = ["configmaps", "serviceaccounts", "daemonsets"]
    verbs      = ["get", "list", "watch", "create", "update", "patch", "delete"]
  }
}

resource "kubernetes_role_binding" "runner_keda_manage_gateway_agents" {
  metadata {
    name      = "adp-runner-keda-manage"
    namespace = kubernetes_namespace.gateway_agents.metadata[0].name

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role.runner_keda_manage_gateway_agents.metadata[0].name
  }

  subject {
    kind      = "Group"
    name      = "adp:trusted-deployment"
    api_group = "rbac.authorization.k8s.io"
  }
}

# -----------------------------------------------------------------------------
# arc-systems: read-only for ARC health verification
# Only created when GitHub Apps are configured (ARC installs arc-systems ns)
# -----------------------------------------------------------------------------

resource "kubernetes_role" "runner_readonly_arc_systems" {
  count = var.enable_github_apps ? 1 : 0

  metadata {
    name      = "adp-runner-readonly"
    namespace = "arc-systems"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  rule {
    api_groups = ["", "apps"]
    resources  = ["pods", "deployments", "replicasets", "events"]
    verbs      = ["get", "list", "watch"]
  }
}

resource "kubernetes_role_binding" "runner_readonly_arc_systems" {
  count = var.enable_github_apps ? 1 : 0

  metadata {
    name      = "adp-runner-readonly"
    namespace = "arc-systems"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role.runner_readonly_arc_systems[0].metadata[0].name
  }

  subject {
    kind      = "Group"
    name      = "adp:trusted-deployment"
    api_group = "rbac.authorization.k8s.io"
  }
}

# -----------------------------------------------------------------------------
# agent-context: deploy lifecycle (configmaps, jobs, pod logs)
# Only created when agent-context module is deployed (namespace exists)
# -----------------------------------------------------------------------------

resource "kubernetes_role" "runner_deploy_agent_context" {
  count = var.enable_agent_context_rbac ? 1 : 0

  metadata {
    name      = "adp-runner-deploy"
    namespace = "agent-context"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  rule {
    api_groups = ["", "batch"]
    resources  = ["configmaps", "jobs", "pods", "pods/log"]
    verbs      = ["get", "list", "watch", "create", "update", "patch", "delete"]
  }
}

resource "kubernetes_role_binding" "runner_deploy_agent_context" {
  count = var.enable_agent_context_rbac ? 1 : 0

  metadata {
    name      = "adp-runner-deploy"
    namespace = "agent-context"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role.runner_deploy_agent_context[0].metadata[0].name
  }

  subject {
    kind      = "Group"
    name      = "adp:trusted-deployment"
    api_group = "rbac.authorization.k8s.io"
  }
}

# -----------------------------------------------------------------------------
# keda: read-only for KEDA health verification
# -----------------------------------------------------------------------------

resource "kubernetes_role" "runner_readonly_keda" {
  metadata {
    name      = "adp-runner-readonly"
    namespace = "keda"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  rule {
    api_groups = ["", "apps"]
    resources  = ["pods", "deployments", "services"]
    verbs      = ["get", "list", "watch"]
  }
}

resource "kubernetes_role_binding" "runner_readonly_keda" {
  metadata {
    name      = "adp-runner-readonly"
    namespace = "keda"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role.runner_readonly_keda.metadata[0].name
  }

  subject {
    kind      = "Group"
    name      = "adp:trusted-deployment"
    api_group = "rbac.authorization.k8s.io"
  }
}

# -----------------------------------------------------------------------------
# ClusterRole: namespace management (only legitimately cluster-scoped operation)
# Restricted to specific named namespaces via resourceNames.
# -----------------------------------------------------------------------------

resource "kubernetes_cluster_role" "runner_namespace_manage" {
  metadata {
    name = "adp-runner-namespace-manage"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  rule {
    api_groups     = [""]
    resources      = ["namespaces"]
    resource_names = ["arc-runners", "adp-gateway-agents", "adp-agents", "adp-gateway", "agent-context", "keda"]
    verbs          = ["get", "list", "delete"]
  }
}

resource "kubernetes_cluster_role_binding" "runner_namespace_manage" {
  metadata {
    name = "adp-runner-namespace-manage"

    labels = {
      "app.kubernetes.io/managed-by" = "terraform"
      "app.kubernetes.io/part-of"    = "adp-agent-factory"
      "app.kubernetes.io/component"  = "runner-rbac"
    }
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = kubernetes_cluster_role.runner_namespace_manage.metadata[0].name
  }

  subject {
    kind      = "Group"
    name      = "adp:trusted-deployment"
    api_group = "rbac.authorization.k8s.io"
  }
}
