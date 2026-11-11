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
  additional_providers = {
    ohio = {
      provider_role_arn   = "arn:aws:iam::123456789012:role/adp-dev-spp-11111111111111111111111111111111"
      provider_role_id    = "AROACCCCCCCCCCCCCCCCC"
      child_boundary_arn  = "arn:aws:iam::123456789012:policy/adp-dev-spp-11111111111111111111111111111111-child-boundary"
      managed_policy_arns = [for suffix in ["network", "identity", "lifecycle", "state-validation"] : "arn:aws:iam::123456789012:policy/adp-dev-spp-11111111111111111111111111111111-${suffix}"]
      secret_arn          = "arn:aws:secretsmanager:us-east-2:123456789012:secret:/adp/dev/superplane/provider/11111111111111111111111111111111-AbCdEf"
    }
  }

}


override_data {
  target = data.aws_iam_role.additional_provider["ohio"]
  values = {
    arn       = "arn:aws:iam::123456789012:role/adp-dev-spp-11111111111111111111111111111111"
    unique_id = "AROACCCCCCCCCCCCCCCCC"
  }
}

run "additional_region_preserves_original_and_adds_exact_scope" {
  command = plan
  assert {
    condition     = sha256(jsonencode({ Version = "2012-10-17", Statement = slice(jsondecode(aws_iam_policy.gateway.policy).Statement, 0, 6) })) == "31cec4dee4517c7389b02cdc3937b8cf620283006e7a6e02dea07118495a1011"
    error_message = "Every original statement must remain byte-identical when adding a provider."
  }
  assert {
    condition = length(jsondecode(aws_iam_policy.gateway.policy).Statement) == 10 && alltrue([
      for i in [6, 7] : jsondecode(aws_iam_policy.gateway.policy).Statement[i].Resource == var.additional_providers.ohio.provider_role_arn
    ]) && toset(jsondecode(aws_iam_policy.gateway.policy).Statement[8].Resource) == setunion(var.additional_providers.ohio.managed_policy_arns, [var.additional_providers.ohio.child_boundary_arn]) && jsondecode(aws_iam_policy.gateway.policy).Statement[9].Resource == var.additional_providers.ohio.secret_arn
    error_message = "The addition must name only the exact role, five policy ARNs and regional secret."
  }
  assert {
    condition = jsonencode([for s in slice(jsondecode(aws_iam_policy.gateway.policy).Statement, 6, 10) : s.Action]) == jsonencode([
      ["sts:AssumeRole", "sts:TagSession"],
      ["iam:GetRole", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies", "iam:GetRolePolicy"],
      ["iam:GetPolicy", "iam:GetPolicyVersion"],
      ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
    ])
    error_message = "Additional provider access must not acquire enrollment, mutation or unrelated actions."
  }
  assert {
    condition     = aws_iam_policy.gateway.name == "adp-dev-superplane-provider-authority" && aws_iam_role_policy_attachment.gateway.role == data.aws_iam_role.gateway.name
    error_message = "Composition must retain the existing named policy and Gateway attachment."
  }
}

run "regional_secret_decrypt_is_exact" {
  command = plan
  variables {
    additional_providers = {
      ohio = merge(var.additional_providers.ohio, {
        secret_kms_key_arns = ["arn:aws:kms:us-east-2:123456789012:key/11111111-1111-1111-1111-111111111111"]
      })
    }
  }
  assert {
    condition     = length(jsondecode(aws_iam_policy.gateway.policy).Statement) == 11 && jsonencode(jsondecode(aws_iam_policy.gateway.policy).Statement[10].Action) == jsonencode(["kms:Decrypt"]) && jsonencode(jsondecode(aws_iam_policy.gateway.policy).Statement[10].Resource) == jsonencode(["arn:aws:kms:us-east-2:123456789012:key/11111111-1111-1111-1111-111111111111"]) && jsondecode(aws_iam_policy.gateway.policy).Statement[10].Condition.StringEquals["kms:ViaService"] == "secretsmanager.us-east-2.amazonaws.com" && jsondecode(aws_iam_policy.gateway.policy).Statement[10].Condition.StringEquals["kms:EncryptionContext:SecretARN"] == var.additional_providers.ohio.secret_arn
    error_message = "Decrypt must bind the exact regional secret, key and Secrets Manager service."
  }
}

run "recreated_additional_role_refused" {
  command = plan
  plan_options {
    target = [aws_iam_policy.gateway]
  }
  override_data {
    target = data.aws_iam_role.additional_provider["ohio"]
    values = {
      arn       = "arn:aws:iam::123456789012:role/adp-dev-spp-11111111111111111111111111111111"
      unique_id = "AROADDDDDDDDDDDDDDDDD"
    }
  }
  expect_failures = [terraform_data.owner]
}

run "different_live_role_arn_refused" {
  command = plan
  override_data {
    target = data.aws_iam_role.additional_provider["ohio"]
    values = {
      arn       = "arn:aws:iam::123456789012:role/adp-dev-spp-22222222222222222222222222222222"
      unique_id = "AROACCCCCCCCCCCCCCCCC"
    }
  }
  expect_failures = [terraform_data.owner]
}

run "foreign_role_account_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { provider_role_arn = "arn:aws:iam::999999999999:role/adp-dev-spp-11111111111111111111111111111111" }) }
  }
  expect_failures = [var.additional_providers]
}

run "wildcard_role_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { provider_role_arn = "arn:aws:iam::123456789012:role/adp-dev-spp-*" }) }
  }
  expect_failures = [var.additional_providers]
}

run "malformed_role_id_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { provider_role_id = "not-an-immutable-role-id" }) }
  }
  expect_failures = [var.additional_providers]
}

run "foreign_boundary_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { child_boundary_arn = "arn:aws:iam::123456789012:policy/unrelated-child-boundary" }) }
  }
  expect_failures = [var.additional_providers]
}

run "extra_policy_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { managed_policy_arns = setunion(var.additional_providers.ohio.managed_policy_arns, ["arn:aws:iam::aws:policy/AdministratorAccess"]) }) }
  }
  expect_failures = [var.additional_providers]
}

run "wrong_policy_suffix_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { managed_policy_arns = [for suffix in ["network", "identity", "lifecycle", "unrelated"] : "arn:aws:iam::123456789012:policy/adp-dev-spp-11111111111111111111111111111111-${suffix}"] }) }
  }
  expect_failures = [var.additional_providers]
}

run "unrelated_secret_suffix_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { secret_arn = "arn:aws:secretsmanager:us-east-2:123456789012:secret:/adp/dev/superplane/provider/22222222222222222222222222222222-AbCdEf" }) }
  }
  expect_failures = [var.additional_providers]
}

run "wildcard_secret_region_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { secret_arn = "arn:aws:secretsmanager:*:123456789012:secret:/adp/dev/superplane/provider/11111111111111111111111111111111-AbCdEf" }) }
  }
  expect_failures = [var.additional_providers]
}

run "foreign_secret_account_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { secret_arn = "arn:aws:secretsmanager:us-east-2:999999999999:secret:/adp/dev/superplane/provider/11111111111111111111111111111111-AbCdEf" }) }
  }
  expect_failures = [var.additional_providers]
}

run "wildcard_secret_suffix_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { secret_arn = "arn:aws:secretsmanager:us-east-2:123456789012:secret:/adp/dev/superplane/provider/11111111111111111111111111111111-*" }) }
  }
  expect_failures = [var.additional_providers]
}

run "wrong_secret_kms_region_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { secret_kms_key_arns = ["arn:aws:kms:us-east-1:123456789012:key/11111111-1111-1111-1111-111111111111"] }) }
  }
  expect_failures = [var.additional_providers]
}

run "foreign_secret_kms_account_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { secret_kms_key_arns = ["arn:aws:kms:us-east-2:999999999999:key/11111111-1111-1111-1111-111111111111"] }) }
  }
  expect_failures = [var.additional_providers]
}

run "wildcard_secret_key_refused" {
  command = plan
  variables {
    additional_providers = { ohio = merge(var.additional_providers.ohio, { secret_kms_key_arns = ["arn:aws:kms:us-east-2:123456789012:key/*"] }) }
  }
  expect_failures = [var.additional_providers]
}

run "duplicate_provider_refused" {
  command = plan
  variables {
    additional_providers = { ohio = var.additional_providers.ohio, duplicate = var.additional_providers.ohio }
  }
  expect_failures = [var.additional_providers]
}

run "oversized_policy_refused" {
  command = plan
  variables {
    additional_providers = { for i in range(4) : "large${i}" => {
      provider_role_arn   = "arn:aws:iam::123456789012:role/adp-dev-spp-${format("%032x", i)}"
      provider_role_id    = "AROACCCCCCCCCCCCCCCCC"
      child_boundary_arn  = "arn:aws:iam::123456789012:policy/adp-dev-spp-${format("%032x", i)}-child-boundary"
      managed_policy_arns = [for suffix in ["network", "identity", "lifecycle", "state-validation"] : "arn:aws:iam::123456789012:policy/adp-dev-spp-${format("%032x", i)}-${suffix}"]
      secret_arn          = "arn:aws:secretsmanager:us-east-2:123456789012:secret:/adp/dev/superplane/provider/${format("%032x", i)}-AbCdEf"
    } }
  }
  override_data {
    target = data.aws_iam_role.additional_provider["large0"]
    values = {
      arn       = "arn:aws:iam::123456789012:role/adp-dev-spp-00000000000000000000000000000000"
      unique_id = "AROACCCCCCCCCCCCCCCCC"
    }
  }
  override_data {
    target = data.aws_iam_role.additional_provider["large1"]
    values = {
      arn       = "arn:aws:iam::123456789012:role/adp-dev-spp-00000000000000000000000000000001"
      unique_id = "AROACCCCCCCCCCCCCCCCC"
    }
  }
  override_data {
    target = data.aws_iam_role.additional_provider["large2"]
    values = {
      arn       = "arn:aws:iam::123456789012:role/adp-dev-spp-00000000000000000000000000000002"
      unique_id = "AROACCCCCCCCCCCCCCCCC"
    }
  }
  override_data {
    target = data.aws_iam_role.additional_provider["large3"]
    values = {
      arn       = "arn:aws:iam::123456789012:role/adp-dev-spp-00000000000000000000000000000003"
      unique_id = "AROACCCCCCCCCCCCCCCCC"
    }
  }
  expect_failures = [aws_iam_policy.gateway]
}
