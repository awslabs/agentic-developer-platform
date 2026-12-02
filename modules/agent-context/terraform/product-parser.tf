# Opt-in preparation. Engine declaration still requires exact runtime and
# enforced network-isolation evidence; installing these resources enables no Product.
variable "product_structure_parser_prepared" {
  type    = bool
  default = false
}

resource "kubernetes_namespace_v1" "product_parser" {
  count = var.product_structure_parser_prepared ? 1 : 0
  metadata {
    name = "agent-context-parser"
    labels = {
      "pod-security.kubernetes.io/enforce" = "restricted"
      "pod-security.kubernetes.io/audit"   = "restricted"
      "pod-security.kubernetes.io/warn"    = "restricted"
    }
  }
}

resource "kubernetes_service_account_v1" "product_parser" {
  count = var.product_structure_parser_prepared ? 1 : 0
  metadata {
    name      = "isolated-parser"
    namespace = kubernetes_namespace_v1.product_parser[0].metadata[0].name
  }
  automount_service_account_token = false
}

resource "kubernetes_network_policy_v1" "product_parser" {
  count = var.product_structure_parser_prepared ? 1 : 0
  metadata {
    name      = "deny-all"
    namespace = kubernetes_namespace_v1.product_parser[0].metadata[0].name
  }
  spec {
    pod_selector {}
    policy_types = ["Ingress", "Egress"]
  }
}

resource "kubernetes_resource_quota_v1" "product_parser" {
  count = var.product_structure_parser_prepared ? 1 : 0
  metadata {
    name      = "parser-bound"
    namespace = kubernetes_namespace_v1.product_parser[0].metadata[0].name
  }
  spec {
    hard = { pods = "2", "limits.cpu" = "4", "limits.memory" = "8Gi" }
  }
}

resource "kubernetes_role_v1" "product_parser" {
  count = var.product_structure_parser_prepared ? 1 : 0
  metadata {
    name      = "product-parser-control"
    namespace = kubernetes_namespace_v1.product_parser[0].metadata[0].name
  }
  rule {
    api_groups = ["batch"]
    resources  = ["jobs"]
    verbs      = ["create", "get", "delete"]
  }
  rule {
    api_groups = [""]
    resources  = ["pods"]
    verbs      = ["get", "list"]
  }
  rule {
    api_groups = [""]
    resources  = ["pods/exec"]
    verbs      = ["create", "get"]
  }
}

resource "kubernetes_role_binding_v1" "product_parser" {
  count = var.product_structure_parser_prepared ? 1 : 0
  metadata {
    name      = "product-parser-control"
    namespace = kubernetes_namespace_v1.product_parser[0].metadata[0].name
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.product_parser[0].metadata[0].name
  }
  subject {
    kind      = "ServiceAccount"
    name      = "gateway-service"
    namespace = "adp-gateway"
  }
}
