mock_provider "kubernetes" {}
variables {
  collector_cell_id = "00000000-0000-0000-0000-000000000001"
  gateway_workload  = "adp-gateway/bedrockgateway"
}

run "only_exact_prerequisites_are_readable" {
  command = plan
  assert {
    condition = (
      kubernetes_cluster_role_v1.namespace.rule[0].api_groups == tolist([""]) &&
      kubernetes_cluster_role_v1.namespace.rule[0].resources == tolist(["namespaces"]) &&
      kubernetes_cluster_role_v1.namespace.rule[0].resource_names == tolist(["adp-insights"]) &&
      kubernetes_cluster_role_v1.namespace.rule[0].verbs == tolist(["get"])
    )
    error_message = "Only the existing Insights namespace may be read; namespace creation/listing is forbidden."
  }
  assert {
    condition = alltrue([for role in kubernetes_role_v1.prerequisite :
      length(role.rule) == 1 && role.rule[0].api_groups == toset(["apps"]) &&
      role.rule[0].resources == toset(["deployments"]) && role.rule[0].verbs == toset(["get"])
      ]) && (
      kubernetes_role_v1.prerequisite["collector"].metadata[0].namespace == "adp-insights-devlake-00000000-0000-0000-0000-000000000001" &&
      kubernetes_role_v1.prerequisite["collector"].rule[0].resource_names == toset(["devlake-00000000-0000-0000-0000-000000000001-worker"]) &&
      kubernetes_role_v1.prerequisite["gateway"].metadata[0].namespace == "adp-gateway" &&
      kubernetes_role_v1.prerequisite["gateway"].rule[0].resource_names == toset(["bedrockgateway"])
    )
    error_message = "Cross-namespace permission must remain get-only on the two selected deployment names."
  }
  assert {
    condition = alltrue([for binding in concat(
      [kubernetes_cluster_role_binding_v1.namespace], values(kubernetes_role_binding_v1.prerequisite)
      ) : length(binding.subject) == 1 && binding.subject[0].kind == "Group" &&
      binding.subject[0].name == "adp:insights-release-read" &&
      binding.role_ref[0].name == "adp-insights-release-read"
    ])
    error_message = "Only the Insights EKS access-entry group may receive the prerequisite permissions."
  }
}

run "reject_wildcard_collector" {
  command = plan
  variables { collector_cell_id = "*" }
  expect_failures = [var.collector_cell_id]
}
run "reject_wildcard_gateway" {
  command = plan
  variables { gateway_workload = "adp-gateway/*" }
  expect_failures = [var.gateway_workload]
}
run "reject_overlapping_gateway" {
  command = plan
  variables { gateway_workload = "adp-insights/bedrockgateway" }
  expect_failures = [kubernetes_role_v1.prerequisite]
}
