# The reviewed coordinator may seed this exact policy before backend init.
# Import the policy, then require a fresh no-change plan for it. This root owns
# only the policy; the original installer-access root retains the role/trust.
variable "installer_state_access" {
  type = object({
    role_arn = string
    role_id  = string
  })
  default  = null
  nullable = true
  validation {
    condition = var.installer_state_access == null ? true : (
      var.installer_state_access.role_arn == "arn:aws:iam::${var.account_id}:role/adp-${var.environment}-superplane-installer-${var.installation_id}" &&
      can(regex("^AROA[A-Z0-9]{17}$", var.installer_state_access.role_id))
    )
    error_message = "Select the original dedicated installer ARN and immutable RoleId."
  }
}

locals {
  reader_state_bucket = "adp-terraform-state-${var.account_id}"
  reader_state_prefix = "${var.environment}/modules/superplane-dedicated-readers"
  reader_state_key    = "${local.reader_state_prefix}/terraform.tfstate"
  reader_state_lock   = "${local.reader_state_bucket}/${local.reader_state_key}"
  reader_state_table  = "arn:aws:dynamodb:${var.region}:${var.account_id}:table/adp-terraform-locks"
  installer_state_policy = {
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "ReaderDefaultWorkspaceState"
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "arn:aws:s3:::${local.reader_state_bucket}/${local.reader_state_key}"
      },
      {
        Sid       = "ReaderBackendEnumeration"
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = "arn:aws:s3:::${local.reader_state_bucket}"
        Condition = { StringLike = { "s3:prefix" = ["${local.reader_state_prefix}/*"] } }
      },
      {
        Sid      = "ReaderBackendLockTableMetadata"
        Effect   = "Allow"
        Action   = "dynamodb:DescribeTable"
        Resource = local.reader_state_table
      },
      {
        Sid      = "ReaderBackendExactLockItems"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"]
        Resource = local.reader_state_table
        Condition = {
          "ForAllValues:StringEquals" = { "dynamodb:LeadingKeys" = [local.reader_state_lock, "${local.reader_state_lock}-md5"] }
          Null                        = { "dynamodb:LeadingKeys" = "false" }
        }
      }
    ]
  }
}

data "aws_iam_role" "installer" {
  count = var.installer_state_access == null ? 0 : 1
  name  = "adp-${var.environment}-superplane-installer-${var.installation_id}"
}

resource "aws_iam_role_policy" "installer_backend" {
  count  = var.installer_state_access == null ? 0 : 1
  name   = "SuperplaneDedicatedReaderState"
  role   = data.aws_iam_role.installer[0].name
  policy = jsonencode(local.installer_state_policy)
  lifecycle {
    prevent_destroy = true
    precondition {
      condition = (
        data.aws_iam_role.installer[0].arn == var.installer_state_access.role_arn &&
        data.aws_iam_role.installer[0].unique_id == var.installer_state_access.role_id
      )
      error_message = "The original installer role was replaced; backend reconciliation refused."
    }
  }
}

resource "aws_iam_role_policy" "installer_workspace_inventory" {
  count = var.installer_state_access == null ? 0 : 1
  name  = "SuperplaneDedicatedReaderWorkspaceInventory"
  role  = data.aws_iam_role.installer[0].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "SelectedReaderWorkspaceClusterMetadata"
      Effect   = "Allow"
      Action   = "eks:DescribeCluster"
      Resource = [for id, name in var.workspace_clusters : "arn:aws:eks:${lookup(var.workspace_regions, id, var.region)}:${var.account_id}:cluster/${name}"]
    }]
  })
  lifecycle {
    prevent_destroy = true
    precondition {
      condition = (
        data.aws_iam_role.installer[0].arn == var.installer_state_access.role_arn &&
        data.aws_iam_role.installer[0].unique_id == var.installer_state_access.role_id
      )
      error_message = "The original installer role was replaced; inventory reconciliation refused."
    }
  }
}

output "installer_backend_policy" {
  value = var.installer_state_access == null ? null : {
    role_arn = var.installer_state_access.role_arn
    role_id  = var.installer_state_access.role_id
    name     = aws_iam_role_policy.installer_backend[0].name
    document = local.installer_state_policy
  }
}
