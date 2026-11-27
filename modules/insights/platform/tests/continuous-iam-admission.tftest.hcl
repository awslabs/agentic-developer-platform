mock_provider "aws" {}
mock_provider "kubernetes" {}

override_data {
  target = data.aws_vpc_endpoint.sts
  values = {
    vpc_endpoint_type     = "Interface"
    private_dns_enabled   = true
    state                 = "available"
    network_interface_ids = ["eni-00000000000000001"]
  }
}

override_data {
  target = data.aws_network_interface.sts
  values = { private_ip = "10.0.1.5" }
}

override_data {
  target = data.aws_eks_cluster.insights
  values = {
    kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16" }]
  }
}

variables {
  insights_gateway_url     = "https://registry.example.invalid/api"
  insights_profile_url     = "https://registry.example.invalid/profile"
  insights_catalog_url     = "https://registry.example.invalid/catalog"
  registry_https_addresses = { "https://registry.example.invalid" = ["192.0.2.8/32"] }

  environment                  = "dev"
  aws_region                   = "us-east-1"
  aws_account_id               = "000000000000"
  enable_worker_repository     = true
  insights_service_gateway_url = "https://abc123def4.execute-api.us-east-1.amazonaws.com/dev"
  insights_export_gateway_url  = "https://abc123def4.execute-api.us-east-1.amazonaws.com/dev/agent"
  worker_image                 = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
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



override_resource {
  target = aws_iam_role.service["worker-reader"]
  values = {
    arn       = "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader"
    unique_id = "AROATESTCURRENTROLEID"
  }
}

override_resource {
  target = aws_s3_bucket.evidence
  values = { arn = "arn:aws:s3:::adp-dev-insights-evidence" }
}

override_resource {
  target = aws_kms_key.evidence
  values = { arn = "arn:aws:kms:us-east-1:000000000000:key/00000000-0000-0000-0000-000000000001" }
}

run "legacy_disabled_configuration_keeps_continuous_iam_off" {
  command = apply
  assert {
    condition     = !contains(flatten([for statement in jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement : statement.Action]), "execute-api:Invoke")
    error_message = "An existing disabled installation must not gain Gateway permissions."
  }
}

run "admitted_iam_survives_before_controller_installation" {
  command = apply
  variables { insights_continuous_iam_admitted = true }
  assert {
    condition     = length([for statement in jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement : statement if contains(statement.Action, "execute-api:Invoke")][0].Resource) == 6
    error_message = "Preserve the six admitted source and native service routes during ordinary rollout."
  }
  assert {
    condition     = anytrue([for resource in [for statement in jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement : statement if contains(statement.Action, "s3:GetObject")][0].Resource : endswith(resource, "/lineage/v1/tenant=*/project=*/*")])
    error_message = "Preserve admitted lineage reads while the runtime is disabled."
  }
  assert {
    condition     = length(kubernetes_cron_job_v1.continuous) == 0 && length(kubernetes_manifest.continuous_https) == 0
    error_message = "IAM admission must not install a controller or enable its runtime networking."
  }
}

run "admitted_iam_requires_exact_service_authorities" {
  command = plan
  variables {
    insights_continuous_iam_admitted = true
    insights_export_gateway_url      = "https://other.example/agent"
  }
  expect_failures = [aws_iam_role_policy.service]
}
