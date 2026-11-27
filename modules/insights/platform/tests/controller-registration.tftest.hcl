mock_provider "aws" {}
mock_provider "kubernetes" {}

override_data {
  target = data.aws_eks_cluster.insights
  values = {
    kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16" }]
  }
}

variables {
  environment              = "dev"
  aws_region               = "us-east-1"
  aws_account_id           = "000000000000"
  enable_worker_repository = true
  worker_image             = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  deployment_role_boundaries = {
    "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"       = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
    "arn:aws:iam::000000000000:role/adp-dev-insights-distiller"     = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
    "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader" = "arn:aws:iam::000000000000:policy/insights-worker-ceiling"
  }
}

override_data {
  target = data.terraform_remote_state.platform
  values = {
    outputs = {
      vpc_id                     = "vpc-00000000000000000"
      eks_cluster_endpoint       = "https://example.invalid"
      eks_cluster_ca_certificate = "Y2VydA=="
      eks_cluster_name           = "example-eks-cluster"
      eks_oidc_issuer            = "oidc.eks.us-east-1.amazonaws.com/id/example"
      eks_oidc_provider_arn      = "arn:aws:iam::000000000000:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/example"
    }
  }
}

override_data {
  target = data.aws_ssm_parameter.insights_agent_registry
  values = { value = "bedrockgw-dev-agent-registry" }
}

override_data {
  target = data.aws_dynamodb_table.insights_agent_registry
  values = {
    name      = "bedrockgw-dev-agent-registry"
    arn       = "arn:aws:dynamodb:us-east-1:000000000000:table/bedrockgw-dev-agent-registry"
    hash_key  = "agent_id"
    range_key = ""
  }
}

override_resource {
  target = aws_iam_role.service["worker-reader"]
  values = {
    arn       = "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader"
    unique_id = "AROATESTCURRENTROLEID"
  }
}

run "existing_installation_does_not_gain_an_identity" {
  command = plan
  plan_options { target = [aws_dynamodb_table_item.insights_controller] }
  assert {
    condition     = length(aws_dynamodb_table_item.insights_controller) == 0
    error_message = "Existing snapshots must remain unregistered until an exact tenant is selected."
  }
}

run "tenant_service_uses_current_role_and_only_project_exports" {
  command = apply
  plan_options { target = [aws_dynamodb_table_item.insights_controller] }
  variables { insights_controller_tenant_id = "example-tenant" }
  assert {
    condition = jsondecode(aws_dynamodb_table_item.insights_controller[0].item) == {
      agent_id          = { S = "adp-dev-insights-controller" }
      agent_name        = { S = "adp-dev-insights-controller" }
      role_arn          = { S = "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader" }
      iam_role_id       = { S = "AROATESTCURRENTROLEID" }
      org_id            = { S = "example-tenant" }
      team_id           = { S = "__insights__" }
      owner             = { S = "insights-terraform" }
      scope             = { S = "internal" }
      status            = { S = "active" }
      credential_scopes = { SS = ["internal:insights:lineage-export", "internal:insights:usage-export"] }
    }
    error_message = "Controller must bind the current role ID and selected tenant without model, raw credential or cross-tenant capabilities."
  }
}

run "platform_tenant_is_rejected" {
  command = plan
  plan_options { target = [aws_dynamodb_table_item.insights_controller] }
  variables { insights_controller_tenant_id = "__platform__" }
  expect_failures = [var.insights_controller_tenant_id]
}

run "foreign_registry_is_rejected" {
  command = plan
  plan_options { target = [aws_dynamodb_table_item.insights_controller] }
  variables { insights_controller_tenant_id = "example-tenant" }
  override_data {
    target = data.aws_dynamodb_table.insights_agent_registry
    values = {
      name      = "bedrockgw-dev-agent-registry"
      arn       = "arn:aws:dynamodb:us-east-1:111111111111:table/bedrockgw-dev-agent-registry"
      hash_key  = "agent_id"
      range_key = ""
    }
  }
  expect_failures = [aws_dynamodb_table_item.insights_controller]
}

run "missing_worker_is_rejected" {
  command = plan
  plan_options { target = [aws_dynamodb_table_item.insights_controller] }
  variables {
    insights_controller_tenant_id = "example-tenant"
    worker_image                  = ""
    enable_worker_repository      = false
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"   = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller" = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
    }
  }
  expect_failures = [aws_dynamodb_table_item.insights_controller]
}
