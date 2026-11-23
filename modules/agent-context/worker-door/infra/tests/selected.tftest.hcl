mock_provider "aws" {}
mock_provider "kubernetes" {}

variables {
  account_id            = "123456789012"
  environment           = "test"
  aws_region            = "us-east-1"
  cluster_name          = "fixture-cluster"
  cluster_endpoint      = "https://eks.example.test"
  cluster_ca            = "Zml4dHVyZQ=="
  oidc_issuer           = "https://oidc.eks.us-east-1.amazonaws.com/id/FIXTURE"
  oidc_provider_arn     = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/FIXTURE"
  rds_host              = "database.example.test"
  rds_resource_id       = "db-FIXTURE"
  rds_master_secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:fixture-master"
  verification_keys     = "{\"fixture\":\"public-key\"}"
  image                 = "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-test-agent-context-context-mcp@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}

run "selected_stored_content_door" {
  command = plan
  assert {
    condition     = jsondecode(aws_iam_role_policy.runtime.policy).Statement[0].Resource == "arn:aws:rds-db:us-east-1:123456789012:dbuser:db-FIXTURE/agent_context_door"
    error_message = "Door database access must target only its exact RDS resource and user."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.bootstrap.policy).Statement[0].Resource == var.rds_master_secret_arn && length(jsondecode(aws_iam_role_policy.bootstrap.policy).Statement) == 1
    error_message = "Bootstrap must only read the exact retained RDS credential."
  }
  assert {
    condition     = kubernetes_config_map_v1.runtime.data.SEMANTIC_SEARCH_ENABLED == "false" && kubernetes_config_map_v1.runtime.data.NEPTUNE_ENABLED == "false"
    error_message = "Stored-content mode must not select unavailable enrichment services."
  }
  assert {
    condition     = jsondecode(aws_iam_role.door["runtime"].assume_role_policy).Statement[0].Condition.StringEquals["oidc.eks.us-east-1.amazonaws.com/id/FIXTURE:sub"] == "system:serviceaccount:agent-context:agent-context-sa"
    error_message = "The Door runtime role must bind its exact service account."
  }
  assert {
    condition     = kubernetes_deployment_v1.door.spec[0].template[0].spec[0].container[0].readiness_probe[0].http_get[0].path == "/ready"
    error_message = "Door readiness must prove access to the current ACL schema."
  }
  assert {
    condition     = aws_s3_bucket.content.force_destroy == false && kubernetes_deployment_v1.door.wait_for_rollout
    error_message = "Retain content and wait for a genuinely ready Door rollout."
  }
}
