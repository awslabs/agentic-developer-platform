mock_provider "aws" {}

override_data {
  target = data.aws_caller_identity.current
  values = {
    account_id = "123456789012"
    arn        = "arn:aws:sts::123456789012:assumed-role/installation-operator/session"
    user_id    = "AROAAAAAAAAAAAAAAAAAA:session"
  }
}
override_data {
  target = data.aws_iam_role.operator
  values = {
    arn       = "arn:aws:iam::123456789012:role/installation-operator"
    unique_id = "AROAAAAAAAAAAAAAAAAAA"
  }
}
override_data {
  target = data.aws_iam_role.provider
  values = {
    arn       = "arn:aws:iam::123456789012:role/adp-dev-spp-01234567890123456789012345678901"
    unique_id = "AROABBBBBBBBBBBBBBBBB"
  }
}

variables {
  environment         = "dev"
  region              = "us-east-1"
  account_id          = "123456789012"
  operator_role_arn   = "arn:aws:iam::123456789012:role/installation-operator"
  operator_role_id    = "AROAAAAAAAAAAAAAAAAAA"
  provider_role_arn   = "arn:aws:iam::123456789012:role/adp-dev-spp-01234567890123456789012345678901"
  provider_role_id    = "AROABBBBBBBBBBBBBBBBB"
  secret_arn          = "arn:aws:secretsmanager:us-east-1:123456789012:secret:provider-abcdef"
  child_boundary_arn  = "arn:aws:iam::123456789012:policy/adp-dev-spp-01234567890123456789012345678901-child-boundary"
  managed_policy_arns = [for suffix in ["network", "identity", "lifecycle", "state-validation"] : "arn:aws:iam::123456789012:policy/adp-dev-spp-01234567890123456789012345678901-${suffix}"]
}

run "gateway_cannot_enroll_authority" {
  command = plan
  assert {
    condition     = toset(jsondecode(aws_iam_policy.gateway.policy).Statement[0].Action) == toset(["dynamodb:GetItem", "dynamodb:ConditionCheckItem"])
    error_message = "Gateway may only read/condition authority; enrollment remains protected-owner-only."
  }
  assert {
    condition     = toset(jsondecode(aws_iam_policy.gateway.policy).Statement[1].Action) == toset(["dynamodb:Query", "dynamodb:PutItem"])
    error_message = "Validation only appends immutable observations in the separate evidence table."
  }
  assert {
    condition     = toset(jsondecode(aws_dynamodb_resource_policy.authority.policy).Statement[1].Condition.StringNotLike["aws:userid"]) == toset([var.operator_role_id, "${var.operator_role_id}:*"])
    error_message = "A recreated operator must not inherit enrollment authority."
  }
  assert {
    condition     = aws_dynamodb_table.authority.deletion_protection_enabled && aws_dynamodb_table.evidence.deletion_protection_enabled
    error_message = "Authority and validation history must remain retained."
  }
  assert {
    condition     = toset(jsondecode(aws_iam_policy.gateway.policy).Statement[4].Resource) == setunion(var.managed_policy_arns, toset([var.child_boundary_arn]))
    error_message = "Policy read scope must name exact four shards and the independent child boundary."
  }
}

run "wrong_operator_identity_refused" {
  command = plan
  variables { operator_role_id = "AROACCCCCCCCCCCCCCCCC" }
  expect_failures = [terraform_data.owner]
}

run "extra_policy_identity_refused" {
  command = plan
  variables { managed_policy_arns = ["arn:aws:iam::aws:policy/AdministratorAccess"] }
  expect_failures = [terraform_data.owner]
}

# Captured from the original single-provider module, before additional-provider
# composition. Omitted optional inputs must preserve the exact policy bytes.
run "legacy_policy_bytes_unchanged" {
  command = plan
  assert {
    condition     = sha256(aws_iam_policy.gateway.policy) == "31cec4dee4517c7389b02cdc3937b8cf620283006e7a6e02dea07118495a1011"
    error_message = "The default single-provider policy must remain byte-identical."
  }
}

run "legacy_kms_policy_bytes_unchanged" {
  command = plan
  variables {
    secret_kms_key_arns = ["arn:aws:kms:us-east-1:123456789012:key/11111111-1111-1111-1111-111111111111"]
  }
  assert {
    condition     = sha256(aws_iam_policy.gateway.policy) == "9fde85ff193ef875f0ad75b0dd760fb9e83eb5355d05e55e04bafb4f36f41bd6"
    error_message = "The existing single-provider KMS statement must remain byte-identical."
  }
}
