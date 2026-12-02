# Existing namespace/prerequisite reads for the Insights deployment identity.
# This module is applied by the cluster's bootstrap operator, never by that role.
terraform {
  required_version = ">= 1.7.0"
  required_providers {
    kubernetes = { source = "hashicorp/kubernetes", version = "~> 2.23" }
  }
}

variable "collector_cell_id" {
  type = string
  validation {
    condition     = can(regex("^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$", var.collector_cell_id))
    error_message = "Select one existing collector cell by canonical UUID."
  }
}
variable "gateway_workload" {
  type = string
  validation {
    condition = can(regex(
      "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?/[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$",
      var.gateway_workload
    ))
    error_message = "Select one exact Gateway namespace/deployment."
  }
}

locals {
  name                = "adp-insights-release-read"
  group               = "adp:insights-release-read"
  collector_namespace = "adp-insights-devlake-${var.collector_cell_id}"
  gateway_namespace   = try(split("/", var.gateway_workload)[0], "")
  deployments = {
    collector = {
      namespace = local.collector_namespace
      name      = "devlake-${var.collector_cell_id}-worker"
    }
    gateway = {
      namespace = local.gateway_namespace
      name      = try(split("/", var.gateway_workload)[1], "")
    }
  }
}

resource "kubernetes_cluster_role_v1" "namespace" {
  metadata { name = local.name }
  rule {
    api_groups     = [""]
    resources      = ["namespaces"]
    resource_names = ["adp-insights"]
    verbs          = ["get"]
  }
}

resource "kubernetes_cluster_role_binding_v1" "namespace" {
  metadata { name = local.name }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "ClusterRole"
    name      = kubernetes_cluster_role_v1.namespace.metadata[0].name
  }
  subject {
    kind      = "Group"
    name      = local.group
    api_group = "rbac.authorization.k8s.io"
  }
}

resource "kubernetes_role_v1" "prerequisite" {
  for_each = local.deployments
  metadata {
    name      = local.name
    namespace = each.value.namespace
  }
  lifecycle {
    precondition {
      condition     = !contains(["adp-insights", local.collector_namespace], local.gateway_namespace)
      error_message = "Gateway must be outside the Insights workload namespaces."
    }
  }
  rule {
    api_groups     = ["apps"]
    resources      = ["deployments"]
    resource_names = [each.value.name]
    verbs          = ["get"]
  }
}

resource "kubernetes_role_binding_v1" "prerequisite" {
  for_each = local.deployments
  metadata {
    name      = local.name
    namespace = each.value.namespace
  }
  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.prerequisite[each.key].metadata[0].name
  }
  subject {
    kind      = "Group"
    name      = local.group
    api_group = "rbac.authorization.k8s.io"
  }
}
