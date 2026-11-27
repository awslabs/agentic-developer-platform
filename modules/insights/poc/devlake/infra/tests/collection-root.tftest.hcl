mock_provider "aws" {}
mock_provider "kubernetes" {}

variables {
  environment    = "dev"
  aws_region     = "us-east-1"
  aws_account_id = "000000000000"
}
override_data {
  target = data.terraform_remote_state.platform[0]
  values = {
    outputs = {
      eks_cluster_endpoint       = "https://example.invalid"
      eks_cluster_ca_certificate = "Y2VydA=="
      eks_cluster_name           = "fixture-cluster"
      eks_oidc_issuer            = "oidc.eks.us-east-1.amazonaws.com/id/fixture"
      eks_oidc_provider_arn      = "arn:aws:iam::000000000000:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/fixture"
    }
  }
}

run "disabled_collection_reads_no_shared_state" {
  command = plan
  assert {
    condition = (length(data.terraform_remote_state.platform) == 0 && length(aws_iam_role.worker) == 0 &&
      length(kubernetes_namespace_v1.collection) == 0 && length(kubernetes_deployment_v1.worker) == 0 &&
    length(aws_iam_role_policy.worker_database) == 0 && length(aws_iam_policy.worker_boundary) == 0 && length(kubernetes_manifest.worker_dns_egress) == 0)
    error_message = "Default-off collection must not read shared state or provision resources."
  }
}

run "enabled_cell_runs_only_with_explicit_config" {
  command = plan
  variables {
    enabled                   = true
    connectors_enabled        = true
    cell_id                   = "fixture-cell"
    existing_db_endpoint      = "fixture.cluster-abc.us-east-1.rds.amazonaws.com"
    existing_db_resource_id   = "cluster-FIXTURE123"
    ca_configmap_name         = "approved-rds-ca"
    schema_manifest_sha256    = "1135c64a6d217c534dca8fd8bf3251f30a10eb5fe4992f1ab03a96e2e4fa6a22"
    worker_image              = "registry.example.invalid/worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    worker_config_secret_name = "approved-cell-config"
    gateway_api_id            = "abc123def4"
    gateway_stage             = "prod"
    allowed_egress_cidrs      = ["10.0.0.0/24"]
    worker_role_boundary_arn  = "arn:aws:iam::000000000000:policy/operator-approved-worker"
    writer_db_username        = "fixture_writer"
    reader_db_username        = "fixture_reader"
  }
  assert {
    condition = (kubernetes_deployment_v1.worker[0].spec[0].replicas == "1" &&
      kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].container[0].security_context[0].run_as_non_root &&
      kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].container[0].image == var.worker_image &&
      join(" ", kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].container[0].args) == "--config /etc/devlake-worker/config.json --pickup" &&
      length(kubernetes_network_policy_v1.deny) == 1 &&
      length(kubernetes_network_policy_v1.worker_egress[0].spec[0].egress) == 2 &&
      kubernetes_network_policy_v1.worker_egress[0].spec[0].egress[0].ports[0].port == "8080" &&
      kubernetes_network_policy_v1.worker_egress[0].spec[0].egress[0].to[0].namespace_selector[0].match_labels["kubernetes.io/metadata.name"] == "adp-gateway" &&
      kubernetes_network_policy_v1.worker_egress[0].spec[0].egress[0].to[0].pod_selector[0].match_labels.app == "bedrockgateway" &&
    kubernetes_network_policy_v1.worker_egress[0].spec[0].egress[1].to[0].ip_block[0].cidr == "10.0.0.0/24")
    error_message = "An explicitly enabled cell must poll with bounded egress and pinned configuration."
  }
  assert {
    condition = (aws_iam_role.worker[0].permissions_boundary == var.worker_role_boundary_arn &&
      contains(keys(kubernetes_service_account_v1.worker[0].metadata[0].annotations), "eks.amazonaws.com/role-arn") &&
      jsondecode(aws_iam_role.worker[0].assume_role_policy).Statement[0].Condition.StringEquals["oidc.eks.us-east-1.amazonaws.com/id/fixture:sub"] == "system:serviceaccount:adp-insights-devlake-fixture-cell:devlake-fixture-cell-worker" &&
      length([for entry in kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].container[0].env : entry if entry.name == "DEVLAKE_DB_AUTH" && entry.value == "iam"]) == 1 &&
      length([for entry in kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].container[0].env : entry if entry.name == "DEVLAKE_DB_USERNAME" && entry.value == "fixture_writer"]) == 1 &&
    length([for entry in kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].container[0].env : entry if entry.name == "DEVLAKE_DB_SSLMODE" && entry.value == "verify-full"]) == 1)
    error_message = "The cell workload must have a bounded identity and IAM/verified-TLS configuration, not a password DSN."
  }
  assert {
    condition = (length([for entry in kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].container[0].env : entry if entry.name == "FEATURE_DEVLAKE_CONNECTORS_ENABLED" && entry.value == "true"]) == 1 &&
    length([for entry in kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].container[0].env : entry if entry.name == "DEVLAKE_COLLECTION_ENABLED" && entry.value == "true"]) == 1)
    error_message = "A selected worker must receive both explicit effective optional deployment flags."
  }
  assert {
    condition = (length(jsondecode(aws_iam_role_policy.worker_database[0].policy).Statement) == 2 &&
      jsondecode(aws_iam_role_policy.worker_database[0].policy).Statement[0].Action == ["rds-db:connect"] &&
      jsondecode(aws_iam_role_policy.worker_database[0].policy).Statement[0].Resource == [
        "arn:aws:rds-db:us-east-1:000000000000:dbuser:cluster-FIXTURE123/fixture_writer",
        "arn:aws:rds-db:us-east-1:000000000000:dbuser:cluster-FIXTURE123/fixture_reader"
    ])
    error_message = "The worker must connect only as its own writer and reader on the selected cell DB resource."
  }
  assert {
    condition = (length(jsondecode(aws_iam_role_policy.worker_database[0].policy).Statement) == 2 &&
      jsondecode(aws_iam_role_policy.worker_database[0].policy).Statement[1].Effect == "Allow" &&
      jsondecode(aws_iam_role_policy.worker_database[0].policy).Statement[1].Action == ["execute-api:Invoke"] &&
      alltrue([for route in [
        "POST/internal/v1/collection-jobs/pickup",
        "POST/internal/v1/collection-jobs/tenant/job/receipt",
        "POST/internal/v1/collection-jobs/tenant/job/claim",
        "POST/internal/v1/collection-jobs/tenant/job/renew",
        "POST/internal/v1/collection-jobs/tenant/job/finish",
        "POST/internal/v1/collection-jobs/tenant/job/export",
        "POST/internal/v1/collection-jobs/tenant/job/published",
        "POST/internal/v1/connector-contexts/resolve",
        "GET/internal/v1/connector-contexts/handle",
        "GET/internal/v1/connector-contexts/handle/page",
        "POST/internal/v1/connector-contexts/handle/derive"
        ] : anytrue([for resource in jsondecode(aws_iam_role_policy.worker_database[0].policy).Statement[1].Resource :
        can(regex("^${replace(resource, "*", ".*")}$", "arn:aws:execute-api:us-east-1:000000000000:abc123def4/prod/${route}"))])
    ]))
    error_message = "The collector must be allowed to invoke every required Gateway callback."
  }
  assert {
    condition = alltrue([for target in [
      "abc987def6/prod/POST/internal/v1/collection-jobs/pickup",
      "abc123def4/foreign/POST/internal/v1/collection-jobs/pickup",
      "abc123def4/prod/DELETE/internal/v1/collection-jobs/tenant/job",
      "abc123def4/prod/POST/internal/v1/admin"
      ] : alltrue([for resource in jsondecode(aws_iam_role_policy.worker_database[0].policy).Statement[1].Resource :
      !can(regex("^${replace(resource, "*", ".*")}$", "arn:aws:execute-api:us-east-1:000000000000:${target}"))])
    ])
    error_message = "The worker policy must not authorize a foreign API, stage, method or unrelated route."
  }
}

run "reject_gateway_wildcards" {
  command = plan
  variables {
    gateway_api_id = "*"
    gateway_stage  = "*"
  }
  expect_failures = [var.gateway_api_id, var.gateway_stage]
}

run "native_uuid_cell_preserves_runtime_identity_and_fits_iam" {
  command = plan
  variables {
    environment               = "prod"
    enabled                   = true
    connectors_enabled        = true
    cell_id                   = "12345678-abcd-4abc-8abc-123456789abc"
    existing_db_endpoint      = "fixture.cluster-abc.us-east-1.rds.amazonaws.com"
    existing_db_resource_id   = "cluster-FIXTURE123"
    ca_configmap_name         = "approved-rds-ca"
    schema_manifest_sha256    = "1135c64a6d217c534dca8fd8bf3251f30a10eb5fe4992f1ab03a96e2e4fa6a22"
    worker_image              = "registry.example.invalid/worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    worker_config_secret_name = "approved-cell-config"
    gateway_api_id            = "abc123def4"
    gateway_stage             = "prod"
    allowed_egress_cidrs      = ["10.0.0.0/24"]
    manage_worker_boundary    = true
    writer_db_username        = "fixture_writer"
    reader_db_username        = "fixture_reader"
  }
  assert {
    condition = (
      length(aws_iam_role.worker[0].name) <= 64 &&
      endswith(aws_iam_role.worker[0].name, "12345678abcd4abc8abc123456789abc-worker") &&
      length([for entry in kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].container[0].env : entry
      if entry.name == "DEVLAKE_CELL_ID" && entry.value == var.cell_id]) == 1 &&
      jsondecode(aws_iam_role.worker[0].assume_role_policy).Statement[0].Condition.StringEquals["oidc.eks.us-east-1.amazonaws.com/id/fixture:sub"] == "system:serviceaccount:adp-insights-devlake-${var.cell_id}:devlake-${var.cell_id}-worker"
    )
    error_message = "Native UUID cells must keep their registered identity and exact service-account trust within the IAM name limit."
  }
  assert {
    condition = (length(aws_iam_policy.worker_boundary) == 1 &&
      aws_iam_policy.worker_boundary[0].policy == aws_iam_role_policy.worker_database[0].policy &&
      !strcontains(aws_iam_policy.worker_boundary[0].policy, "iam:") &&
      !strcontains(aws_iam_policy.worker_boundary[0].policy, "s3:") &&
    !strcontains(aws_iam_policy.worker_boundary[0].policy, "migrator"))
    error_message = "The collector ceiling must allow only its exact DB users and native collection callbacks."
  }
}

run "reject_collection_without_connectors" {
  command = plan
  variables {
    enabled                  = true
    cell_id                  = "fixture-cell"
    existing_db_endpoint     = "fixture.cluster-abc.us-east-1.rds.amazonaws.com"
    existing_db_resource_id  = "cluster-FIXTURE123"
    ca_configmap_name        = "approved-rds-ca"
    schema_manifest_sha256   = "1135c64a6d217c534dca8fd8bf3251f30a10eb5fe4992f1ab03a96e2e4fa6a22"
    worker_image             = "registry.example.invalid/worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    worker_role_boundary_arn = "arn:aws:iam::000000000000:policy/operator-approved-worker"
    writer_db_username       = "fixture_writer"
    reader_db_username       = "fixture_reader"
  }
  expect_failures = [aws_iam_role.worker[0]]
}

run "reject_schema_mismatch" {
  command = plan
  variables {
    enabled                  = true
    connectors_enabled       = true
    cell_id                  = "fixture-cell"
    existing_db_endpoint     = "fixture.cluster-abc.us-east-1.rds.amazonaws.com"
    existing_db_resource_id  = "cluster-FIXTURE123"
    ca_configmap_name        = "approved-rds-ca"
    schema_manifest_sha256   = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    worker_image             = "registry.example.invalid/worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    worker_role_boundary_arn = "arn:aws:iam::000000000000:policy/operator-approved-worker"
    writer_db_username       = "fixture_writer"
    reader_db_username       = "fixture_reader"
  }
  expect_failures = [aws_iam_role.worker[0]]
}

run "reject_unregistered_reader" {
  command = plan
  variables {
    enabled                   = true
    connectors_enabled        = true
    cell_id                   = "fixture-cell"
    existing_db_endpoint      = "fixture.cluster-abc.us-east-1.rds.amazonaws.com"
    existing_db_resource_id   = "cluster-FIXTURE123"
    ca_configmap_name         = "approved-rds-ca"
    schema_manifest_sha256    = "1135c64a6d217c534dca8fd8bf3251f30a10eb5fe4992f1ab03a96e2e4fa6a22"
    worker_image              = "registry.example.invalid/worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    worker_config_secret_name = "approved-cell-config"
    gateway_api_id            = "abc123def4"
    gateway_stage             = "prod"
    allowed_egress_cidrs      = ["10.0.0.0/24"]
    worker_role_boundary_arn  = "arn:aws:iam::000000000000:policy/operator-approved-worker"
    writer_db_username        = "fixture_writer"
    reader_db_username        = "fixture_writer"
  }
  expect_failures = [aws_iam_role.worker[0]]
}

run "ongoing_collection_tracks_only_its_aws_destinations" {
  command = plan
  variables {
    enable_dns_egress         = true
    enabled                   = true
    connectors_enabled        = true
    cell_id                   = "fixture-cell"
    existing_db_endpoint      = "fixture.cluster-abc.us-east-1.rds.amazonaws.com"
    existing_db_resource_id   = "cluster-FIXTURE123"
    ca_configmap_name         = "approved-rds-ca"
    schema_manifest_sha256    = "1135c64a6d217c534dca8fd8bf3251f30a10eb5fe4992f1ab03a96e2e4fa6a22"
    worker_image              = "registry.example.invalid/worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    worker_config_secret_name = "approved-cell-config"
    gateway_api_id            = "abc123def4"
    gateway_stage             = "prod"
    allowed_egress_cidrs      = ["10.0.0.0/24"]
    worker_role_boundary_arn  = "arn:aws:iam::000000000000:policy/operator-approved-worker"
    writer_db_username        = "fixture_writer"
    reader_db_username        = "fixture_reader"
  }
  assert {
    condition = (
      kubernetes_deployment_v1.worker[0].spec[0].template[0].spec[0].node_selector["eks.amazonaws.com/compute-type"] == "auto" &&
      length(kubernetes_manifest.worker_dns_egress) == 1 &&
      length(kubernetes_manifest.worker_dns_egress[0].manifest.spec.egress) == 3 &&
      kubernetes_manifest.worker_dns_egress[0].manifest.spec.egress[0].to[0].domainNames == ["abc123def4.execute-api.us-east-1.amazonaws.com"] &&
      kubernetes_manifest.worker_dns_egress[0].manifest.spec.egress[1].to[0].domainNames == ["sts.us-east-1.amazonaws.com"] &&
      kubernetes_manifest.worker_dns_egress[0].manifest.spec.egress[2].to[0].domainNames == [var.existing_db_endpoint] &&
      kubernetes_manifest.worker_dns_egress[0].manifest.spec.egress[2].ports[0].port == 5432 &&
      length(kubernetes_network_policy_v1.deny) == 1
    )
    error_message = "Ongoing collection must follow only its exact AWS hosts on enforcing nodes while retaining default deny."
  }
}
