# Select only after the coordinator returns real resource identities. The
# original installer imports this policy and requires a fresh no-change plan.
variable "installer_reader_material_access" {
  type = object({
    reader_auth_secret_arn   = string
    reader_access_entry_arns = map(string)
    observation_secret_arn   = string
  })
  default  = null
  nullable = true
  validation {
    condition = var.installer_reader_material_access == null ? true : (
      can(regex("^arn:aws:secretsmanager:${var.region}:${var.account_id}:secret:adp/${var.environment}/superplane/dedicated-reader-auth-[A-Za-z0-9]{6}$", var.installer_reader_material_access.reader_auth_secret_arn)) &&
      can(regex("^arn:aws:secretsmanager:${var.region}:${var.account_id}:secret:adp/${var.environment}/superplane/observation-[A-Za-z0-9]{6}$", var.installer_reader_material_access.observation_secret_arn)) &&
      toset(keys(var.installer_reader_material_access.reader_access_entry_arns)) == toset(keys(var.workspace_clusters))
    )
    error_message = "Pin actual named Secret ARNs and exactly the selected workspace entry identities."
  }
}

data "aws_secretsmanager_secret" "reader_observation_source" {
  count = var.installer_reader_material_access == null ? 0 : 1
  arn   = var.installer_reader_material_access.observation_secret_arn
}

resource "aws_iam_role_policy" "installer_reader_material" {
  count = var.installer_reader_material_access == null ? 0 : 1
  name  = "SuperplaneDedicatedReaderMaterial"
  role  = "adp-${var.environment}-superplane-installer-${var.installation_id}"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReaderRoleMetadata"
        Effect   = "Allow"
        Action   = ["iam:GetRole", "iam:ListRolePolicies", "iam:GetRolePolicy", "iam:ListAttachedRolePolicies", "iam:ListRoleTags"]
        Resource = "arn:aws:iam::${var.account_id}:role/${local.role_name}"
      },
      {
        Sid      = "ReaderEntryMetadata"
        Effect   = "Allow"
        Action   = ["eks:DescribeAccessEntry", "eks:ListAssociatedAccessPolicies"]
        Resource = [for id in sort(keys(var.workspace_clusters)) : var.installer_reader_material_access.reader_access_entry_arns[id]]
      },
      {
        Sid      = "ReaderAuthMaterial"
        Effect   = "Allow"
        Action   = ["secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy", "secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue"]
        Resource = var.installer_reader_material_access.reader_auth_secret_arn
      },
      {
        Sid      = "OriginalObservationMaterial"
        Effect   = "Allow"
        Action   = ["secretsmanager:DescribeSecret", "secretsmanager:GetResourcePolicy", "secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue", "secretsmanager:UpdateSecretVersionStage"]
        Resource = var.installer_reader_material_access.observation_secret_arn
      }
    ]
  })
  lifecycle {
    prevent_destroy = true
    precondition {
      condition = var.installer_state_access == null ? false : (
        data.aws_iam_role.installer[0].arn == var.installer_state_access.role_arn &&
        data.aws_iam_role.installer[0].unique_id == var.installer_state_access.role_id
      )
      error_message = "Reader material access requires the original installer ARN and immutable RoleId."
    }
    precondition {
      condition = (
        var.installer_reader_material_access.reader_auth_secret_arn == aws_secretsmanager_secret.reader_auth.arn &&
        alltrue([for id, entry in aws_eks_access_entry.reader : var.installer_reader_material_access.reader_access_entry_arns[id] == entry.access_entry_arn]) &&
        data.aws_secretsmanager_secret.reader_observation_source[0].arn == var.installer_reader_material_access.observation_secret_arn &&
        try(data.aws_secretsmanager_secret.reader_observation_source[0].tags.SuperplaneInstallation, "") == var.installation_id
      )
      error_message = "Reader material access differs from the app-owned resources or original observation source."
    }
  }
}
