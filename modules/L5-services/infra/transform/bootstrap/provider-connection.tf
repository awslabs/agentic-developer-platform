# This input is intentionally independent of endpoint authorizations: publishing
# an endpoint policy must never silently expand a selected Product role.
variable "provider_connection_policy" {
  description = "Optional, explicitly reviewed identity policy on an existing Product connection role. Does not modify role trust."
  type = object({
    role_name    = string
    package_arns = list(string)
  })
  default  = null
  nullable = true
  validation {
    condition = var.provider_connection_policy == null ? true : (
      can(regex("^[A-Za-z0-9+=,.@_-]+$", var.provider_connection_policy.role_name)) &&
      length(var.provider_connection_policy.package_arns) > 0 &&
      length(distinct(var.provider_connection_policy.package_arns)) == length(var.provider_connection_policy.package_arns) &&
      alltrue([for arn in var.provider_connection_policy.package_arns :
        can(regex("^arn:aws:transform-custom:${var.aws_region}:${var.aws_account_id}:package/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)?$", arn))
      ])
    )
    error_message = "Select one existing role name and exact, distinct package ARNs in this deployment account and region."
  }
}

locals {
  provider_connection_enabled = var.provider_connection_policy == null ? {} : { selected = var.provider_connection_policy }
}

data "aws_iam_role" "provider_connection" {
  for_each = local.provider_connection_enabled
  name     = each.value.role_name
}

resource "aws_iam_role_policy" "provider_connection" {
  for_each = local.provider_connection_enabled
  name     = "adp-${var.environment}-transform-provider"
  role     = data.aws_iam_role.provider_connection[each.key].name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["transform-custom:GetTransformationPackageUrl", "transform-custom:ExecuteTransformation"]
        Resource = each.value.package_arns
        Condition = { StringEquals = {
          "aws:RequestedRegion" = var.aws_region
          "aws:SourceVpce"      = try(aws_vpc_endpoint.provider["selected"].id, "unconfigured")
        } }
      },
      {
        Effect   = "Allow"
        Action   = ["transform-custom:ConverseStream"]
        Resource = ["*"]
        Condition = { StringEquals = {
          "aws:RequestedRegion" = var.aws_region
          "aws:SourceVpce"      = try(aws_vpc_endpoint.provider["selected"].id, "unconfigured")
        } }
      }
    ]
  })
  lifecycle {
    precondition {
      condition = var.provider_endpoint == null ? false : anytrue([
        for authorization in var.provider_endpoint.authorizations : (
          authorization.role_arn == data.aws_iam_role.provider_connection[each.key].arn &&
          toset(authorization.package_arns) == toset(each.value.package_arns)
        )
      ])
      error_message = "Identity authority requires a matching exact endpoint role/package authorization."
    }
  }
}
