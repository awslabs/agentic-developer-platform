# Compose reviewed regional providers into the existing Gateway policy. This
# grants no enrollment authority and adds no role, trust or policy attachment.
variable "additional_providers" {
  type = map(object({
    provider_role_arn   = string
    provider_role_id    = string
    child_boundary_arn  = string
    managed_policy_arns = set(string)
    secret_arn          = string
    secret_kms_key_arns = optional(set(string), [])
  }))
  default = {}
  validation {
    condition = alltrue([for provider in values(var.additional_providers) : (
      can(regex("^arn:aws:iam::${var.account_id}:role/adp-${var.environment}-spp-[a-f0-9]{32}$", provider.provider_role_arn)) &&
      can(regex("^AROA[A-Z0-9]{16,32}$", provider.provider_role_id)) &&
      provider.provider_role_arn != var.provider_role_arn &&
      provider.child_boundary_arn == "${replace(provider.provider_role_arn, ":role/", ":policy/")}-child-boundary" &&
      provider.managed_policy_arns == toset([for suffix in ["network", "identity", "lifecycle", "state-validation"] : "${replace(provider.provider_role_arn, ":role/", ":policy/")}-${suffix}"]) &&
      can(regex("^arn:aws:secretsmanager:[a-z]{2}(-[a-z]+)+-[0-9]+:${var.account_id}:secret:/adp/${var.environment}/superplane/provider/${trimprefix(basename(provider.provider_role_arn), "adp-${var.environment}-spp-")}-[A-Za-z0-9]{6}$", provider.secret_arn)) &&
      alltrue([for arn in provider.secret_kms_key_arns : can(regex("^arn:aws:kms:${try(split(":", provider.secret_arn)[3], "")}:${var.account_id}:key/[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$", arn))])
    )]) && length(distinct([for provider in values(var.additional_providers) : provider.provider_role_arn])) == length(var.additional_providers)
    error_message = "Additional providers require unique same-account provider ARN/RoleId pairs, their exact five policy ARNs, the matching regional ExternalId secret and exact same-region secret KMS keys."
  }
}

data "aws_iam_role" "additional_provider" {
  for_each = var.additional_providers
  name     = basename(each.value.provider_role_arn)
}

locals {
  additional_provider_statements = flatten([for provider in values(var.additional_providers) : concat([
    { Sid = "AdditionalProviderSession${substr(sha256(provider.provider_role_arn), 0, 16)}", Effect = "Allow", Action = ["sts:AssumeRole", "sts:TagSession"], Resource = provider.provider_role_arn },
    { Sid = "AdditionalProviderRolePolicy${substr(sha256(provider.provider_role_arn), 0, 16)}", Effect = "Allow", Action = ["iam:GetRole", "iam:ListRolePolicies", "iam:ListAttachedRolePolicies", "iam:GetRolePolicy"], Resource = provider.provider_role_arn },
    { Sid = "AdditionalImmutableBoundaries${substr(sha256(provider.provider_role_arn), 0, 16)}", Effect = "Allow", Action = ["iam:GetPolicy", "iam:GetPolicyVersion"], Resource = concat([provider.child_boundary_arn], sort(tolist(provider.managed_policy_arns))) },
    { Sid = "AdditionalProviderTrustMaterial${substr(sha256(provider.provider_role_arn), 0, 16)}", Effect = "Allow", Action = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"], Resource = provider.secret_arn }
    ], length(provider.secret_kms_key_arns) == 0 ? [] : [{
      Sid       = "DecryptAdditionalProviderSecret${substr(sha256(provider.provider_role_arn), 0, 16)}", Effect = "Allow", Action = ["kms:Decrypt"], Resource = sort(tolist(provider.secret_kms_key_arns)),
      Condition = { StringEquals = { "kms:ViaService" = "secretsmanager.${split(":", provider.secret_arn)[3]}.amazonaws.com", "kms:EncryptionContext:SecretARN" = provider.secret_arn } }
  }])])
}
