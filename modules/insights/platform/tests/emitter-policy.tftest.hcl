mock_provider "aws" {}
mock_provider "kubernetes" {}

override_data {
  target = data.aws_eks_cluster.insights
  values = {
    kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16" }]
  }
}

variables {
  environment    = "dev"
  aws_region     = "us-east-1"
  aws_account_id = "000000000000"
  deployment_role_boundaries = {
    "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"   = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
    "arn:aws:iam::000000000000:role/adp-dev-insights-distiller" = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
  }
  insights_gateway_url = "https://gateway.example"
  insights_profile_url = "https://profile.example"
  insights_catalog_url = "https://catalog.example/v1/catalog"
  registry_https_addresses = {
    "https://gateway.example"                                = ["192.0.2.10/32"]
    "https://profile.example"                                = ["192.0.2.11/32"]
    "https://catalog.example"                                = ["2001:db8::12/128"]
    "https://a1b2c3d4e5.execute-api.us-east-1.amazonaws.com" = ["192.0.2.14/32"]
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
  target = aws_s3_bucket.evidence
  values = {
    arn = "arn:aws:s3:::adp-dev-insights-evidence"
    id  = "adp-dev-insights-evidence"
  }
}

override_data {
  target = data.aws_prefix_list.s3
  values = { cidr_blocks = ["198.51.100.0/24"] }
}

override_data {
  target = data.aws_vpc_endpoint.sts
  values = {
    vpc_endpoint_type     = "Interface"
    private_dns_enabled   = true
    state                 = "available"
    network_interface_ids = ["eni-00000000000000001", "eni-00000000000000002"]
  }
}

override_data {
  target = data.aws_network_interface.sts["eni-00000000000000001"]
  values = { private_ip = "10.0.1.10" }
}

override_data {
  target = data.aws_network_interface.sts["eni-00000000000000002"]
  values = { private_ip = "10.0.2.10" }
}

run "service_writes_are_prefix_limited" {
  command = apply
  variables {
    environment    = "dev"
    aws_region     = "us-east-1"
    aws_account_id = "000000000000"
  }

  assert {
    condition = alltrue([for service, role in aws_iam_role.service :
      role.permissions_boundary == var.deployment_role_boundaries["arn:aws:iam::000000000000:role/adp-dev-insights-${service}"]
    ])
    error_message = "Each service must retain its exact operator-approved permissions boundary."
  }
  assert {
    condition     = length(aws_ecr_repository.services) == 2 && !contains(keys(aws_iam_role.service), "worker-reader")
    error_message = "Default-off worker must not create a repository or workload role on the infra stage."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.service["emitter"].policy).Statement[3].Action == ["s3:PutObject"]
    error_message = "Emitter must have only PutObject permission on evidence objects."
  }
  assert {
    condition = toset(jsondecode(aws_iam_role_policy.service["emitter"].policy).Statement[3].Resource) == toset([
      "arn:aws:s3:::adp-dev-insights-evidence/assurance/v1/l5/insights/contributions/*",
      "arn:aws:s3:::adp-dev-insights-evidence/registry/v1/tenant=*/project=*/*"
    ])
    error_message = "Emitter may write only its L5 contribution and scoped registry objects."
  }
  assert {
    condition = alltrue([for resource in jsondecode(aws_iam_role_policy.service["emitter"].policy).Statement[3].Resource :
      length(regexall("^${replace(resource, "*", ".*")}$", "arn:aws:s3:::adp-dev-insights-evidence/assurance/v1/team/other/report.json")) == 0
    ])
    error_message = "Emitter must not write evidence outside the Insights prefix."
  }
  assert {
    condition = alltrue([for resource in jsondecode(aws_iam_role_policy.service["emitter"].policy).Statement[3].Resource :
      length(regexall("^${replace(resource, "*", ".*")}$", "arn:aws:s3:::another-bucket/assurance/v1/team/insights/report.json")) == 0
    ])
    error_message = "Emitter must not write into other buckets."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.service["distiller"].policy).Statement[3].Action == ["s3:PutObject"]
    error_message = "Distiller must not write outside Insights results."
  }
  assert {
    condition     = length(regexall("^${replace(jsondecode(aws_iam_role_policy.service["distiller"].policy).Statement[3].Resource[0], "*", ".*")}$", "arn:aws:s3:::adp-dev-insights-evidence/assurance/v1/team/other/report.json")) == 0
    error_message = "Distiller must not write into other evidence prefixes."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.service["distiller"].policy).Statement[2].Action == ["s3:GetObject"]
    error_message = "Distiller may only read other assurance evidence."
  }
  assert {
    condition = (jsondecode(aws_iam_role_policy.service["emitter"].policy).Statement[2].Action == ["s3:GetObject"] &&
      toset(jsondecode(aws_iam_role_policy.service["emitter"].policy).Statement[2].Resource) == toset([
        "arn:aws:s3:::adp-dev-insights-evidence/assurance/v1/l5/insights/contributions/*",
        "arn:aws:s3:::adp-dev-insights-evidence/registry/v1/tenant=*/project=*/*"
    ]))
    error_message = "Emitter readback must be limited to contributions and its registry."
  }
  assert {
    condition     = !strcontains(aws_iam_role_policy.service["emitter"].policy, "s3:DeleteObject")
    error_message = "The receiver must retain versioned history and must not delete objects."
  }
}

run "collector_repository_does_not_activate_workloads" {
  command = plan
  variables { enable_collector_repository = true }
  assert {
    condition = (contains(keys(aws_ecr_repository.services), "collector") &&
      aws_ecr_repository.services["collector"].image_tag_mutability == "IMMUTABLE" &&
      length(kubernetes_deployment_v1.service) == 0 &&
    !contains(keys(aws_iam_role.service), "worker-reader"))
    error_message = "Publishing a collector image must not install a workload or create reader IAM."
  }
}

run "continuous_controller_is_disabled_by_default" {
  command = plan
  assert {
    condition     = length(kubernetes_cron_job_v1.continuous) == 0
    error_message = "Optional controller must not create collection jobs by default."
  }
}

run "continuous_controller_uses_admitted_worker" {
  command = plan
  variables {
    insights_source_refresh_enabled = true
    insights_service_gateway_url    = "https://a1b2c3d4e5.execute-api.us-east-1.amazonaws.com/dev"
    insights_cell_id                = "cell-a"
    enable_worker_repository        = true
    worker_image                    = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"       = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller"     = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader" = "arn:aws:iam::000000000000:policy/insights-reader-ceiling"
    }
  }
  assert {
    condition = (length(kubernetes_cron_job_v1.continuous) == 1 &&
      kubernetes_cron_job_v1.continuous["primary"].spec[0].schedule == "* * * * *" &&
      kubernetes_cron_job_v1.continuous["primary"].spec[0].job_template[0].spec[0].template[0].spec[0].service_account_name == "insights-worker-reader" &&
    kubernetes_cron_job_v1.continuous["primary"].spec[0].job_template[0].spec[0].template[0].spec[0].container[0].image == var.worker_image)
    error_message = "Enabled controller must use the immutable worker and its own workload identity."
  }
}

run "each_project_has_an_independent_controller" {
  command = plan
  variables {
    insights_source_refresh_enabled = true
    insights_service_gateway_url    = "https://a1b2c3d4e5.execute-api.us-east-1.amazonaws.com/dev"
    insights_cell_id                = "cell-a"
    insights_additional_cell_ids    = ["11111111-1111-4111-8111-111111111111"]
    enable_worker_repository        = true
    worker_image                    = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"       = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller"     = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader" = "arn:aws:iam::000000000000:policy/insights-reader-ceiling"
    }
  }
  assert {
    condition = (length(kubernetes_cron_job_v1.continuous) == 2 && alltrue([
      for key, cell in { primary = "cell-a", "11111111-1111-4111-8111-111111111111" = "11111111-1111-4111-8111-111111111111" } :
      kubernetes_cron_job_v1.continuous[key].spec[0].concurrency_policy == "Forbid" &&
      one([for env in kubernetes_cron_job_v1.continuous[key].spec[0].job_template[0].spec[0].template[0].spec[0].container[0].env : env.value if env.name == "INSIGHTS_CELL_ID"]) == cell
      ]) && kubernetes_cron_job_v1.continuous["primary"].metadata[0].name == "insights-continuous" &&
    kubernetes_cron_job_v1.continuous["11111111-1111-4111-8111-111111111111"].metadata[0].name == "insights-cell-11111111-1111-4111-8111-111111111111")
    error_message = "Each selected project must have an independent schedule and its own cell identity."
  }
  assert {
    condition     = alltrue([for job in kubernetes_cron_job_v1.continuous : length(job.metadata[0].name) <= 52])
    error_message = "CronJob names must fit Kubernetes limits for full-length cell IDs."
  }
}

run "worker_reader_only_sees_registry_with_bucket_key_context" {
  command = plan
  variables {
    enable_worker_repository = true
    worker_image             = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"       = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller"     = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader" = "arn:aws:iam::000000000000:policy/insights-reader-ceiling"
    }
  }
  assert {
    condition = (contains(keys(aws_ecr_repository.services), "worker") &&
      aws_iam_role.service["worker-reader"].permissions_boundary == var.deployment_role_boundaries["arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader"] &&
      jsondecode(aws_iam_role.service["worker-reader"].assume_role_policy).Statement[0].Condition.StringEquals["oidc.eks.us-east-1.amazonaws.com/id/example:sub"] == "system:serviceaccount:adp-insights:insights-worker-reader" &&
      kubernetes_deployment_v1.service["worker"].spec[0].template[0].spec[0].service_account_name == "insights-worker-reader" &&
      tonumber(kubernetes_deployment_v1.service["worker"].spec[0].replicas) == 1 &&
      kubernetes_deployment_v1.service["worker"].spec[0].template[0].spec[0].container[0].readiness_probe[0].http_get[0].path == "/health" &&
      kubernetes_service_v1.worker[0].spec[0].type == "ClusterIP" &&
    length(kubernetes_network_policy_v1.worker_ingress[0].spec[0].ingress[0].from) == 1)
    error_message = "Worker stage must have a ready private service with its own exact reader trust and role boundary."
  }
  assert {
    condition = (length(jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement) == 5 &&
      jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement[2].Action == ["s3:GetObject"] &&
      toset(jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement[2].Resource) == toset(["arn:aws:s3:::adp-dev-insights-evidence/registry/v1/tenant=*/project=*/*", "arn:aws:s3:::adp-dev-insights-evidence/pipelines/v1/*", "arn:aws:s3:::adp-dev-insights-evidence/datasets/v2/*", "arn:aws:s3:::adp-dev-insights-evidence/sources/v2/slots/*"]) &&
      toset(jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement[0].Condition.StringLike["s3:prefix"]) == toset(["registry/v1/tenant=*/project=*/*", "pipelines/v1/*", "datasets/v2/*", "sources/v2/slots/*"]) &&
      toset(jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement[3].Resource) == toset(["arn:aws:s3:::adp-dev-insights-evidence/pipelines/v1/*", "arn:aws:s3:::adp-dev-insights-evidence/datasets/v2/*", "arn:aws:s3:::adp-dev-insights-evidence/sources/v2/slots/*"]) &&
      jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement[4].Action == ["kms:GenerateDataKey"] &&
    !strcontains(aws_iam_role_policy.service["worker-reader"].policy, "s3:DeleteObject"))
    error_message = "Worker reads registry facts and writes only separate versioned pipeline objects."
  }
  assert {
    condition = alltrue([for service, policy in aws_iam_role_policy.service :
      jsondecode(policy.policy).Statement[1].Condition.StringEquals["kms:ViaService"] == "s3.us-east-1.amazonaws.com" &&
      jsondecode(policy.policy).Statement[1].Condition.StringEquals["kms:EncryptionContext:aws:s3:arn"] == "arn:aws:s3:::adp-dev-insights-evidence"
    ]) && one(one(aws_s3_bucket_server_side_encryption_configuration.evidence.rule).apply_server_side_encryption_by_default).kms_master_key_id == aws_kms_key.evidence.arn
    error_message = "Decrypt must use only the evidence bucket-key context through regional S3."
  }
  assert {
    condition = (jsondecode(aws_iam_role_policy.service["emitter"].policy).Statement[4].Action == ["kms:GenerateDataKey"] &&
      jsondecode(aws_iam_role_policy.service["emitter"].policy).Statement[4].Condition.StringEquals["kms:EncryptionContext:aws:s3:arn"] == "arn:aws:s3:::adp-dev-insights-evidence" &&
      alltrue([for resource in jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement[2].Resource :
        length(regexall("^${replace(resource, "*", ".*")}$", "arn:aws:s3:::adp-dev-insights-evidence/assurance/v1/l5/insights/contributions/foreign.json")) == 0 &&
        length(regexall("^${replace(resource, "*", ".*")}$", "arn:aws:s3:::other-bucket/registry/v1/tenant=foreign/project=other/facts.json")) == 0
    ]))
    error_message = "Writer key generation is bucket-context-bound; reader cannot reach assurance or foreign bucket objects."
  }
}

run "reject_worker_without_first_time_repository_authority" {
  command = plan
  variables {
    worker_image = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"       = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller"     = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader" = "arn:aws:iam::000000000000:policy/insights-reader-ceiling"
    }
  }
  expect_failures = [aws_iam_role.service]
}

run "reject_worker_without_exact_reader_boundary" {
  command = plan
  variables {
    enable_worker_repository = true
    worker_image             = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
  }
  expect_failures = [aws_iam_role.service]
}

run "services_satisfy_restricted_pod_security" {
  command = plan
  variables {
    environment     = "dev"
    aws_region      = "us-east-1"
    aws_account_id  = "000000000000"
    emitter_image   = "example.invalid/emitter@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    distiller_image = "example.invalid/distiller@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
  }

  assert {
    condition     = kubernetes_namespace_v1.insights.metadata[0].labels["pod-security.kubernetes.io/enforce"] == "restricted"
    error_message = "Insights must retain restricted pod admission."
  }
  assert {
    condition = length(kubernetes_deployment_v1.service) == 2 && alltrue([
      for deployment in kubernetes_deployment_v1.service :
      try(deployment.spec[0].template[0].spec[0].security_context[0].seccomp_profile[0].type == "RuntimeDefault", false)
    ])
    error_message = "Both Insights services must explicitly select RuntimeDefault seccomp to satisfy restricted pod admission."
  }
  assert {
    condition = alltrue([
      for service_account in kubernetes_service_account_v1.service :
      lookup(service_account.metadata[0].annotations, "eks.amazonaws.com/sts-regional-endpoints", "false") == "true"
    ])
    error_message = "Both service identities must use regional STS to reach the platform's private endpoint."
  }
  assert {
    condition     = tonumber(kubernetes_deployment_v1.service["emitter"].spec[0].replicas) == 1 && tonumber(kubernetes_deployment_v1.service["distiller"].spec[0].replicas) == 0
    error_message = "Installed emitter must run; unqualified distiller stays stopped."
  }
  assert {
    condition     = kubernetes_service_v1.l5_emitter[0].spec[0].type == "ClusterIP" && length(kubernetes_network_policy_v1.l5_emitter_ingress.spec[0].ingress[0].from) == 1
    error_message = "The receiver must be private and ingress must use one combined namespace/pod peer."
  }
  assert {
    condition = anytrue([
      for rule in kubernetes_network_policy_v1.allowed.spec[0].egress :
      toset(flatten([for peer in rule.to : [for block in peer.ip_block : block.cidr]])) == toset(["10.0.1.10/32", "10.0.2.10/32"]) &&
      length(rule.ports) == 1 && rule.ports[0].port == "443" && rule.ports[0].protocol == "TCP"
    ])
    error_message = "STS egress must allow only HTTPS to the platform endpoint's exact interface addresses."
  }
}

run "reject_sts_without_private_dns" {
  command = plan
  variables {
    environment    = "dev"
    aws_region     = "us-east-1"
    aws_account_id = "000000000000"
  }
  override_data {
    target = data.aws_vpc_endpoint.sts
    values = {
      vpc_endpoint_type     = "Interface"
      private_dns_enabled   = false
      state                 = "available"
      network_interface_ids = ["eni-00000000000000001"]
    }
  }
  expect_failures = [data.aws_vpc_endpoint.sts]
}

run "reject_sts_without_interfaces" {
  command = plan
  variables {
    environment    = "dev"
    aws_region     = "us-east-1"
    aws_account_id = "000000000000"
  }
  override_data {
    target = data.aws_vpc_endpoint.sts
    values = {
      vpc_endpoint_type     = "Interface"
      private_dns_enabled   = true
      state                 = "available"
      network_interface_ids = []
    }
  }
  expect_failures = [data.aws_vpc_endpoint.sts]
}

run "reject_missing_role_admission" {
  command = plan
  variables { deployment_role_boundaries = {} }
  expect_failures = [aws_iam_role.service]
}

run "reject_unlisted_service_role" {
  command = plan
  variables {
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-prod-insights-emitter"  = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller" = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
    }
  }
  expect_failures = [aws_iam_role.service]
}

run "reject_missing_boundary" {
  command = plan
  variables {
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"   = null
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller" = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
    }
  }
  expect_failures = [var.deployment_role_boundaries]
}

run "reject_wildcard_boundary" {
  command = plan
  variables {
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"   = "arn:aws:iam::000000000000:policy/*"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller" = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
    }
  }
  expect_failures = [var.deployment_role_boundaries]
}

run "reject_cross_account_boundary" {
  command = plan
  variables {
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"   = "arn:aws:iam::000000000001:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller" = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
    }
  }
  expect_failures = [aws_iam_role.service]
}

run "registry_https_egress_is_origin_and_port_scoped" {
  command = plan
  variables {
    emitter_image        = "example.invalid/emitter@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    insights_profile_url = "https://profile.example:8443/v1/products"
    registry_https_addresses = {
      "https://gateway.example"      = ["192.0.2.10/32"]
      "https://profile.example:8443" = ["192.0.2.11/32"]
      "https://catalog.example"      = ["2001:db8::12/128"]
      "https://unrelated.example"    = ["192.0.2.99/32"]
    }
  }
  assert {
    condition = toset(kubernetes_network_policy_v1.registry_https.spec[0].pod_selector[0].match_expressions[0].values) == toset([
      "insights-emitter", "insights-worker"
    ])
    error_message = "Only the registry runtimes may use the additional HTTPS path."
  }
  assert {
    condition = toset(flatten([for rule in kubernetes_network_policy_v1.registry_https.spec[0].egress : [
      for peer in rule.to : "${rule.ports[0].protocol}:${rule.ports[0].port}:${peer.ip_block[0].cidr}"
    ]])) == toset(["TCP:443:192.0.2.10/32", "TCP:8443:192.0.2.11/32", "TCP:443:2001:db8::12/128"])
    error_message = "Permit only configured HTTPS origins at their exact addresses and ports; unrelated admitted entries must not open egress."
  }
  assert {
    condition     = length(kubernetes_network_policy_v1.registry_https.spec[0].egress) == 3 && length(kubernetes_network_policy_v1.deny.spec[0].egress) == 0
    error_message = "The namespace must remain default-deny with no unrestricted rule."
  }
  assert {
    condition     = length(kubernetes_manifest.continuous_https) == 0
    error_message = "Ordinary releases must not require the optional DNS policy API."
  }
}

run "reject_missing_https_admission" {
  command = plan
  variables {
    emitter_image            = "example.invalid/emitter@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    registry_https_addresses = {}
  }
  expect_failures = [kubernetes_deployment_v1.service]
}

run "reject_https_network_range" {
  command = plan
  variables {
    registry_https_addresses = { "https://gateway.example" = ["192.0.2.0/24"] }
  }
  expect_failures = [var.registry_https_addresses]
}

run "reject_https_empty_destinations" {
  command = plan
  variables {
    registry_https_addresses = { "https://gateway.example" = [] }
  }
  expect_failures = [var.registry_https_addresses]
}

run "reject_https_invalid_port" {
  command = plan
  variables {
    registry_https_addresses = { "https://gateway.example:65536" = ["192.0.2.10/32"] }
  }
  expect_failures = [var.registry_https_addresses]
}

run "live_api_prefix_and_disabled_worker_features" {
  command = plan
  variables {
    insights_gateway_url = "https://gateway.example/api"
    emitter_image        = "example.invalid/emitter@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  assert {
    condition     = { for item in kubernetes_deployment_v1.service["emitter"].spec[0].template[0].spec[0].container[0].env : item.name => item.value }["INSIGHTS_GATEWAY_URL"] == "https://gateway.example/api"
    error_message = "Forwarded authority calls must retain the deployed API base path."
  }
  assert {
    condition     = { for item in kubernetes_deployment_v1.service["emitter"].spec[0].template[0].spec[0].container[0].env : item.name => item.value }["INSIGHTS_ADMISSION_ENABLED"] == "false"
    error_message = "Installing an emitter must not implicitly enable source admission."
  }
}

run "story_activation_requires_cursor_secret" {
  command = plan
  variables {
    enable_worker_repository     = true
    worker_image                 = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    insights_story_trace_enabled = true
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"       = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller"     = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader" = "arn:aws:iam::000000000000:policy/insights-reader-ceiling"
    }
  }
  expect_failures = [kubernetes_deployment_v1.service["worker"]]
}

run "admitted_worker_uses_secret_and_bounded_upload_writes" {
  command = plan
  variables {
    enable_worker_repository             = true
    worker_image                         = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    insights_admission_enabled           = true
    insights_dataset_publication_enabled = true
    insights_story_trace_enabled         = true
    worker_cursor_secret_name            = "insights-worker-cursor"
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"       = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller"     = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader" = "arn:aws:iam::000000000000:policy/insights-reader-ceiling"
    }
  }
  assert {
    condition = alltrue([for name in ["INSIGHTS_ADMISSION_ENABLED", "INSIGHTS_DATASET_PUBLICATION_ENABLED", "INSIGHTS_STORY_TRACE_ENABLED"] :
      { for item in kubernetes_deployment_v1.service["worker"].spec[0].template[0].spec[0].container[0].env : item.name => item.value }[name] == "true"
    ])
    error_message = "Reviewed worker activation flags must reach the actual container."
  }
  assert {
    condition     = kubernetes_deployment_v1.service["worker"].spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root
    error_message = "The container must preserve the namespace's restricted non-root admission policy."
  }
  assert {
    condition     = one([for item in kubernetes_deployment_v1.service["worker"].spec[0].template[0].spec[0].container[0].env : item if item.name == "INSIGHTS_PIPELINE_CURSOR_SECRET"]).value_from[0].secret_key_ref[0].name == "insights-worker-cursor"
    error_message = "Cursor signing must use the existing Secret reference."
  }
  assert {
    condition = toset(jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement[3].Resource) == toset([
      "arn:aws:s3:::adp-dev-insights-evidence/pipelines/v1/*",
      "arn:aws:s3:::adp-dev-insights-evidence/datasets/v2/*",
      "arn:aws:s3:::adp-dev-insights-evidence/sources/v2/slots/*",
      "arn:aws:s3:::adp-dev-insights-evidence/registry/v1/tenant=*/project=*/uploads/*",
      "arn:aws:s3:::adp-dev-insights-evidence/registry/v1/tenant=*/project=*/quarantine/*"
    ])
    error_message = "Story publication may seal uploads and quarantine failures, but must not write arbitrary registry facts or cursors."
  }
}

run "native_service_release_limits_its_additional_writes" {
  command = plan
  variables {
    enable_worker_repository        = true
    insights_source_refresh_enabled = true
    insights_native_refresh_enabled = true
    insights_service_gateway_url    = "https://a1b2c3d4e5.execute-api.us-east-1.amazonaws.com/dev"
    insights_export_gateway_url     = "https://a1b2c3d4e5.execute-api.us-east-1.amazonaws.com/dev/agent"
    insights_cell_id                = "cell-a"
    worker_image                    = "000000000000.dkr.ecr.us-east-1.amazonaws.com/adp-dev-insights-worker@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    deployment_role_boundaries = {
      "arn:aws:iam::000000000000:role/adp-dev-insights-emitter"       = "arn:aws:iam::000000000000:policy/insights-emitter-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-distiller"     = "arn:aws:iam::000000000000:policy/insights-distiller-ceiling"
      "arn:aws:iam::000000000000:role/adp-dev-insights-worker-reader" = "arn:aws:iam::000000000000:policy/insights-reader-ceiling"
    }
  }
  assert {
    condition = toset([for rule in kubernetes_manifest.continuous_https[0].manifest.spec.egress :
      "${rule.ports[0].protocol}:${rule.ports[0].port}:${rule.to[0].domainNames[0]}"
      ]) == toset([
      "TCP:443:gateway.example", "TCP:443:profile.example", "TCP:443:catalog.example",
      "TCP:443:a1b2c3d4e5.execute-api.us-east-1.amazonaws.com"
    ])
    error_message = "DNS rotation must allow only the configured exact HTTPS hosts and ports."
  }
  assert {
    condition = (toset(kubernetes_manifest.continuous_https[0].manifest.spec.podSelector.matchExpressions[0].values) ==
      toset(["insights-emitter", "insights-worker"]) &&
      alltrue([for rule in kubernetes_manifest.continuous_https[0].manifest.spec.egress : !can(rule.to[0].ipBlock)]) &&
      length(kubernetes_network_policy_v1.registry_https.spec[0].egress) == 0 &&
    length(kubernetes_network_policy_v1.deny.spec[0].egress) == 0)
    error_message = "Domain admission must preserve workload selection and default-deny without IP-range fallback."
  }
  assert {
    condition = (kubernetes_deployment_v1.service["worker"].spec[0].template[0].spec[0].node_selector["eks.amazonaws.com/compute-type"] == "auto" &&
    kubernetes_cron_job_v1.continuous["primary"].spec[0].job_template[0].spec[0].template[0].spec[0].node_selector["eks.amazonaws.com/compute-type"] == "auto")
    error_message = "DNS-filtered workloads must run on nodes that enforce EKS Auto Mode domain policies."
  }
  assert {
    condition = (alltrue([for key, value in kubernetes_service_v1.worker[0].spec[0].selector :
      lookup(kubernetes_deployment_v1.service["worker"].spec[0].template[0].metadata[0].labels, key, "") == value]) &&
      !alltrue([for key, value in kubernetes_service_v1.worker[0].spec[0].selector :
    lookup(kubernetes_cron_job_v1.continuous["primary"].spec[0].job_template[0].spec[0].template[0].metadata[0].labels, key, "") == value]))
    error_message = "The HTTP reader Service must select worker servers, never controller pods."
  }
  assert {
    condition = (contains(kubernetes_network_policy_v1.registry_https.spec[0].pod_selector[0].match_expressions[0].values,
      kubernetes_cron_job_v1.continuous["primary"].spec[0].job_template[0].spec[0].template[0].metadata[0].labels["app"]) &&
      kubernetes_cron_job_v1.continuous["primary"].spec[0].job_template[0].spec[0].template[0].spec[0].service_account_name ==
    kubernetes_service_account_v1.service["worker-reader"].metadata[0].name)
    error_message = "Isolating reader traffic must preserve the controller's HTTPS egress and workload identity."
  }
  assert {
    condition = (one([for item in kubernetes_cron_job_v1.continuous["primary"].spec[0].job_template[0].spec[0].template[0].spec[0].container[0].env : item if item.name == "INSIGHTS_NATIVE_REFRESH_ENABLED"]).value == "true" &&
      one([for item in kubernetes_cron_job_v1.continuous["primary"].spec[0].job_template[0].spec[0].template[0].spec[0].container[0].env : item if item.name == "INSIGHTS_NATIVE_ADMISSION_URL"]).value == "https://insights.invalid" &&
      contains(jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement[2].Resource, "arn:aws:s3:::adp-dev-insights-evidence/lineage/v1/tenant=*/project=*/*") &&
      toset(jsondecode(aws_iam_role_policy.service["worker-reader"].policy).Statement[3].Resource) == toset([
        "arn:aws:s3:::adp-dev-insights-evidence/pipelines/v1/*",
        "arn:aws:s3:::adp-dev-insights-evidence/datasets/v2/*",
        "arn:aws:s3:::adp-dev-insights-evidence/sources/v2/slots/*",
        "arn:aws:s3:::adp-dev-insights-evidence/registry/v1/tenant=*/project=*/uploads/*",
        "arn:aws:s3:::adp-dev-insights-evidence/registry/v1/tenant=*/project=*/quarantine/*",
        "arn:aws:s3:::adp-dev-insights-evidence/lineage/v1/tenant=*/project=*/*"
    ]))
    error_message = "Native service release must bind in-process admission and permit only scoped upload and lineage objects."
  }
}
