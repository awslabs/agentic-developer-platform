resource "kubernetes_role_v1" "tools_release" {
  count = var.environment == "dev" ? 1 : 0

  metadata {
    name      = "adp-tools-release"
    namespace = "adp-gateway"
  }

  rule {
    api_groups     = ["apps"]
    resources      = ["deployments"]
    resource_names = ["tools-facade"]
    verbs          = ["get", "patch", "update", "watch"]
  }

  rule {
    api_groups     = [""]
    resources      = ["services"]
    resource_names = ["tools-facade"]
    verbs          = ["get", "patch", "update"]
  }

  rule {
    api_groups     = [""]
    resources      = ["serviceaccounts"]
    resource_names = ["tools-facade", "tools-facade-reconciler"]
    verbs          = ["get", "patch", "update"]
  }

  rule {
    api_groups     = ["batch"]
    resources      = ["cronjobs"]
    resource_names = ["tools-facade-reconciler"]
    verbs          = ["get", "patch", "update"]
  }

  depends_on = [module.eks]
}

resource "kubernetes_role_binding_v1" "tools_release" {
  count = var.environment == "dev" ? 1 : 0

  metadata {
    name      = "adp-tools-release"
    namespace = "adp-gateway"
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.tools_release[0].metadata[0].name
  }

  subject {
    kind      = "Group"
    name      = "adp:tools-release-${var.environment}"
    api_group = "rbac.authorization.k8s.io"
  }
}
