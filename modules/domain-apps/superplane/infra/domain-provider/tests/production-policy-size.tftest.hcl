# Full-length synthetic identities; this file has independent mock state.
mock_provider "aws" {
  mock_data "aws_caller_identity" { defaults = { account_id = "111122223333" } }
  mock_data "aws_iam_role" { defaults = { arn = "arn:aws:iam::111122223333:role/gateway", unique_id = "AROAABCDEFGHIJKLMNOP" } }
  mock_resource "aws_iam_policy" { defaults = { arn = "arn:aws:iam::111122223333:policy/adp-dev-spp-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-child-boundary" } }
  mock_resource "aws_iam_role" { defaults = { arn = "arn:aws:iam::111122223333:role/adp-dev-spp-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", unique_id = "AROAABCDEFGHIJKLMNOP" } }
}
variables {
  account_id                 = "111122223333"
  aws_region                 = "us-east-1"
  environment                = "dev"
  installation_id            = "aaaaaaaaaaaaaaaaaaaaaaaa"
  org_id                     = "00000000-0000-4000-8000-000000000001"
  workspace_id               = "00000000-0000-5000-8000-000000000002"
  gateway_role_arn           = "arn:aws:iam::111122223333:role/gateway"
  gateway_role_id            = "AROAABCDEFGHIJKLMNOP"
  beneficiary_user_id        = "fixture-beneficiary"
  external_id                = "fixture-only-not-a-real-external-id-0000"
  node_image_repository_arns = ["arn:aws:ecr:us-east-1:111122223333:repository/reviewed-controller"]
}

run "production_shaped_policy_sizes" {
  command = apply
  override_resource {
    target = aws_iam_role.provider
    values = { arn = "arn:aws:iam::111122223333:role/adp-dev-spp-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", unique_id = "AROAABCDEFGHIJKLMNOP" }
  }
  override_resource {
    target = aws_iam_policy.child_boundary
    values = { arn = "arn:aws:iam::111122223333:policy/adp-dev-spp-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-child-boundary" }
  }
  variables {
    aws_region        = "us-west-2"
    management_region = "us-east-1"
    state_region      = "us-east-1"
    node_image_repository_arns = [
      "arn:aws:ecr:us-west-2:111122223333:repository/fixture-controller-images",
      "arn:aws:ecr:us-west-2:111122223333:repository/fixture-bootstrap-observer",
      "arn:aws:ecr:us-west-2:111122223333:repository/fixture-probes",
      "arn:aws:ecr:us-west-2:111122223333:repository/fixture-node-images",
      "arn:aws:ecr:us-west-2:111122223333:repository/fixture-workspace-agents",
      "arn:aws:ecr:us-west-2:111122223333:repository/fixture",
      "arn:aws:ecr:us-west-2:111122223333:repository/fixture-system-runtime",
      "arn:aws:ecr:us-west-2:111122223333:repository/fixture-os",
    ]
    execution = {
      kms_key_arn                   = "arn:aws:kms:us-west-2:111122223333:key/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
      actor_role_arns               = ["arn:aws:iam::111122223333:role/adp-dev-spa-aaaaaaaaaaaaaaaaaaaa-installer", "arn:aws:iam::111122223333:role/adp-dev-spa-aaaaaaaaaaaaaaaaaaaa-registrar", "arn:aws:iam::111122223333:role/adp-dev-spa-aaaaaaaaaaaaaaaaaaaa-supervisor"]
      state_bucket                  = "adp-terraform-state-111122223333"
      lock_table                    = "adp-terraform-locks"
      node_image_ids                = ["ami-0123456789abcdef1"]
      node_instance_types           = ["t3.small"]
      validation_image_id           = "ami-0123456789abcdef0"
      validation_instance_type      = "t3.small"
      validation_subnet_id          = "subnet-01234567"
      validation_security_group_ids = ["sg-0123456789abcdef0"]
    }
  }
  assert {
    condition = (
      alltrue([for policy in aws_iam_policy.execution : length(policy.policy) <= 6144]) &&
      length(aws_iam_policy.execution["identity"].policy) > 5900 &&
      length(aws_iam_policy.execution["lifecycle"].policy) > 6000 &&
      length(aws_iam_policy.execution["state-validation"].policy) > 5900 &&
      contains(local.policy_shard_indexes["lifecycle"], 55) &&
      !contains(local.policy_shard_indexes["state-validation"], 55)
    )
    error_message = "Production-length provider/actor/bucket names and cross-region reads must fit each complete managed-policy document."
  }
}
