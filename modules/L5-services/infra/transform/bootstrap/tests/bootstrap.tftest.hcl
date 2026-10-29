mock_provider "aws" {
  mock_data "aws_eks_cluster" {
    defaults = { endpoint = "https://example.eks.amazonaws.com", certificate_authority = [{ data = "ZXhhbXBsZQ==" }] }
  }
}
mock_provider "kubernetes" {}

variables {
  aws_region        = "us-east-1"
  aws_account_id    = "000000000000"
  environment       = "example"
  worker_role_arn   = "arn:aws:iam::000000000000:role/adp-example-l5-transform-worker"
  worker_role_name  = "adp-example-l5-transform-worker"
  gateway_role_name = "adp-example-gateway"
  executor = {
    cluster_name       = "example-isolated"
    node_name          = "example-node"
    node_uid           = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    provider_namespace = "example-transform-provider"
    check_namespace    = "example-transform-checks"
    provider_image     = "example.invalid/transform@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    check_image        = "example.invalid/checks@sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    provider_cidrs     = ["192.0.2.1/32"]
  }
}

run "operator_bootstrap_is_scoped" {
  command = plan
  override_resource {
    target          = aws_s3_bucket.executor["selected"]
    values          = { arn = "arn:aws:s3:::example-transform-artifacts" }
    override_during = plan
  }
  assert {
    condition = aws_ecr_repository.executor.name == "adp-example-l5-transform-executor" && (
      aws_eks_access_entry.worker["selected"].principal_arn == var.worker_role_arn
    ) && kubernetes_cluster_role_v1.node_observer["selected"].rule[0].resource_names == tolist([var.executor.node_name])
    error_message = "Only the selected worker and qualified node may receive control access."
  }
  assert {
    condition     = length(kubernetes_role_v1.worker["checks"].rule) == 3 && kubernetes_resource_quota_v1.executor["provider"].spec[0].hard.pods == "5"
    error_message = "Check workers must have no Secret rule, and provider concurrency stays at five."
  }
  assert {
    condition     = length(kubernetes_network_policy_v1.deny["checks"].spec[0].egress) == 0 && length(kubernetes_network_policy_v1.deny["checks"].spec[0].ingress) == 0
    error_message = "Repository checks require denied ingress and egress."
  }
  assert {
    condition     = alltrue([for account in kubernetes_service_account_v1.sandbox : account.automount_service_account_token == false])
    error_message = "Sandbox Pods must use service accounts without automatic Kubernetes credentials."
  }
  assert {
    condition = aws_iam_role_policy.gateway_artifact_reads["selected"].role == var.gateway_role_name && jsondecode(aws_iam_role_policy.gateway_artifact_reads["selected"].policy) == {
      Version = "2012-10-17", Statement = [{
        Effect = "Allow", Action = ["s3:GetObjectVersion"], Resource = [
          "${aws_s3_bucket.executor["selected"].arn}/l5/transform/qualification/catalog.json",
          "${aws_s3_bucket.executor["selected"].arn}/l5/transform/artifacts/*"
        ]
      }]
    }
    error_message = "Gateway may only read exact retained object versions; no writes, listing, cluster or provider grants."
  }
}

run "repository_only_before_images_exist" {
  command = plan
  variables {
    executor          = null
    gateway_role_name = null
  }
  assert {
    condition     = aws_ecr_repository.executor.name == "adp-example-l5-transform-executor" && aws_ecr_repository.executor.image_tag_mutability == "IMMUTABLE"
    error_message = "Repository-only bootstrap must create the immutable image repository."
  }
  assert {
    condition = alltrue([
      length(data.aws_eks_cluster.executor) == 0,
      length(data.aws_eks_cluster_auth.executor) == 0,
      length(aws_eks_access_entry.worker) == 0,
      length(aws_iam_role_policy.executor_artifacts) == 0,
      length(aws_iam_role_policy.gateway_artifact_reads) == 0,
      length(aws_s3_bucket.executor) == 0,
      length(aws_s3_bucket_versioning.executor) == 0,
      length(aws_s3_bucket_public_access_block.executor) == 0,
      length(aws_s3_bucket_lifecycle_configuration.executor) == 0,
      length(kubernetes_namespace_v1.executor) == 0,
      length(kubernetes_service_account_v1.sandbox) == 0,
      length(kubernetes_role_v1.worker) == 0,
      length(kubernetes_role_binding_v1.worker) == 0,
      length(kubernetes_cluster_role_v1.node_observer) == 0,
      length(kubernetes_cluster_role_binding_v1.node_observer) == 0,
      length(kubernetes_network_policy_v1.deny) == 0,
      length(kubernetes_network_policy_v1.provider) == 0,
      length(kubernetes_resource_quota_v1.executor) == 0,
      length(output.worker_environment) == 0,
      output.executor_artifact_bucket == null,
    ])
    error_message = "Null executor must perform no cluster lookup and create no IAM, bucket, node, or runtime resources."
  }
}

run "executor_requires_gateway_reader" {
  command = plan
  variables { gateway_role_name = null }
  expect_failures = [aws_iam_role_policy.gateway_artifact_reads]
}
