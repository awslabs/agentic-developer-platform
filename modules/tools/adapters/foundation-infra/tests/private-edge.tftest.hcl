mock_provider "aws" {
  mock_data "aws_caller_identity" { defaults = { account_id = "123456789012" } }
  mock_data "aws_region" { defaults = { region = "us-east-1" } }
  mock_data "aws_eks_cluster" {
    defaults = {
      arn      = "arn:aws:eks:us-east-1:123456789012:cluster/reviewed-cluster"
      status   = "ACTIVE"
      identity = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/TESTCLUSTER" }] }]
    }
  }
  mock_data "aws_iam_openid_connect_provider" {
    defaults = {
      url            = "oidc.eks.us-east-1.amazonaws.com/id/TESTCLUSTER"
      client_id_list = ["sts.amazonaws.com"]
    }
  }
}
mock_provider "kubernetes" {
  mock_resource "kubernetes_ingress_v1" {
    defaults = {
      status = [{ load_balancer = [{ ingress = [{ hostname = "internal-fixture-123.us-east-1.elb.amazonaws.com", ip = "" }] }] }]
    }
  }
}

variables {
  aws_account_id         = "123456789012"
  aws_region             = "us-east-1"
  environment            = "dev"
  cluster_name           = "reviewed-cluster"
  namespace              = "reviewed-adapters"
  oidc_provider_arn      = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/TESTCLUSTER"
  runtime_role_name      = "reviewed-adapter-runtime"
  runtime_verifier_group = "adp:runtime-verifier-review"
}

run "foundation_does_not_implicitly_expose_connectors" {
  command = plan
  assert {
    condition     = length(kubernetes_ingress_v1.adapter_private) == 0 && output.private_edge == null
    error_message = "Existing foundation deployments must retain their default private-edge configuration."
  }
}

run "private_connector_ingress" {
  command = apply
  variables { private_edge_enabled = true }
  assert {
    condition = (
      kubernetes_ingress_v1.adapter_private[0].metadata[0].namespace == var.namespace &&
      kubernetes_ingress_v1.adapter_private[0].metadata[0].name == "tool-adapters-private" &&
      kubernetes_ingress_v1.adapter_private[0].spec[0].ingress_class_name == "alb" &&
      kubernetes_ingress_v1.adapter_private[0].metadata[0].annotations["alb.ingress.kubernetes.io/scheme"] == "internal" &&
      kubernetes_ingress_v1.adapter_private[0].metadata[0].annotations["alb.ingress.kubernetes.io/target-type"] == "ip" &&
      kubernetes_ingress_v1.adapter_private[0].metadata[0].annotations["alb.ingress.kubernetes.io/listen-ports"] == jsonencode([{ HTTP = 80 }]) &&
      kubernetes_ingress_v1.adapter_private[0].metadata[0].annotations["alb.ingress.kubernetes.io/healthcheck-path"] == "/readyz" &&
      kubernetes_ingress_v1.adapter_private[0].wait_for_load_balancer
    )
    error_message = "The adapter must get its own internal ALB with the real readiness endpoint and named Service."
  }
  assert {
    condition = (
      toset([for route in kubernetes_ingress_v1.adapter_private[0].spec[0].rule[0].http[0].path : route.path]) == toset([
        "/internal/v1/tools/atlassian/mcp", "/internal/v1/tools/github/mcp",
        "/internal/v1/tools/jira/mcp", "/internal/v1/tools/slack/mcp"
      ]) &&
      length(kubernetes_ingress_v1.adapter_private[0].spec[0].rule[0].http[0].path) == 4 &&
      alltrue([for route in kubernetes_ingress_v1.adapter_private[0].spec[0].rule[0].http[0].path :
        route.path_type == "Exact" && route.backend[0].service[0].name == "tool-adapters" &&
        route.backend[0].service[0].port[0].number == 80
      ])
    )
    error_message = "Only the four exact MCP paths may reach the adapter; no core, wildcard or authorization route is exposed."
  }
  assert {
    condition = (
      output.private_edge.hostname == "internal-fixture-123.us-east-1.elb.amazonaws.com" &&
      output.private_edge.namespace == var.namespace && output.private_edge.ingress == "tool-adapters-private"
    )
    error_message = "Preparation must consume the observed ingress hostname rather than a manually supplied hostname."
  }
}

run "another_namespace_is_supported" {
  command = plan
  variables {
    private_edge_enabled = true
    namespace            = "second-adapters"
  }
  assert {
    condition     = kubernetes_ingress_v1.adapter_private[0].metadata[0].namespace == "second-adapters"
    error_message = "The private ingress must follow the selected adapter namespace."
  }
}
