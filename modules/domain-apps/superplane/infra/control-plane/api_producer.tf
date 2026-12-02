# Explicit dedicated API identity. Existing controller/SkyPilot roles are unchanged.
variable "api_producer_role" {
  description = "Optional exact producer API target for the dedicated API role. Preserve on subsequent plans."
  type = object({
    api_id = string
    stage  = string
  })
  default = null
  validation {
    condition = var.api_producer_role == null ? true : (
      can(regex("^[a-z0-9]{10}$", var.api_producer_role.api_id)) &&
      can(regex("^[A-Za-z0-9_-]{1,128}$", var.api_producer_role.stage))
    )
    error_message = "The producer target requires an exact API ID and stage."
  }
}

variable "management_workspace_actor_roles" {
  description = "Optional installed same-account issuer/projector roles for management namespaces; role trust remains with their original owner."
  type        = list(string)
  default     = []
  validation {
    condition = length(var.management_workspace_actor_roles) <= 2 && alltrue([
      for arn in var.management_workspace_actor_roles : can(regex("^arn:aws:iam::${var.account_id}:role/[A-Za-z0-9+=,.@_/-]+$", arn))
    ])
    error_message = "Management namespace access requires at most two exact same-account installed roles."
  }
}

locals {
  api_producer_name = "${local.name_prefix}-api-producer"
  api_producer_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = local.oidc_provider_arn }
      Condition = { StringEquals = {
        "${local.oidc_issuer}:sub" = "system:serviceaccount:${var.namespace}:superplane-api"
        "${local.oidc_issuer}:aud" = "sts.amazonaws.com"
      } }
    }]
  })
  api_producer_policy = var.api_producer_role == null ? null : jsonencode({
    Version = "2012-10-17"
    Statement = concat([{
      Effect = "Allow"
      Action = "execute-api:Invoke"
      Resource = concat([for route in ["producer-readiness", "issue-admission", "verify-run", "dispatch", "binding-proof", "current-identity", "current-identity/readiness", "serving-result"] :
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/${route}"
        ], [
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/credential-evidence",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/credential-assume-role",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/recover-undispatched",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/recover-uncredentialed",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/recover-unstarted-planning",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/complete-saved-plan",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/partial-apply-observation",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/repair-partial-apply",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/recover-unstarted-bootstrap",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/recover-settled-bootstrap",
        "arn:aws:execute-api:${var.aws_region}:${var.account_id}:${var.api_producer_role.api_id}/${var.api_producer_role.stage}/POST/internal/v1/controller-execution/recover-interrupted-planning"
      ])
      }], length(var.management_workspace_actor_roles) == 0 ? [] : [
      { Effect = "Allow", Action = "sts:AssumeRole", Resource = sort(distinct(var.management_workspace_actor_roles)) },
      { Effect = "Allow", Action = "iam:GetRole", Resource = ["arn:aws:iam::${var.account_id}:role/${local.api_producer_name}"] }
    ])
  })
}

resource "aws_iam_role" "api_producer" {
  count               = var.api_producer_role == null ? 0 : 1
  name                = "${local.name_prefix}-api-producer"
  path                = "/"
  assume_role_policy  = local.api_producer_trust
  managed_policy_arns = []
  inline_policy {
    name   = local.api_producer_name
    policy = local.api_producer_policy
  }
}

output "api_producer_role" {
  description = "Applied identity, checked before the API ServiceAccount is changed."
  value = var.api_producer_role == null ? null : {
    arn     = aws_iam_role.api_producer[0].arn
    role_id = aws_iam_role.api_producer[0].unique_id
  }
}

output "management_workspace_required_actor_trust" {
  description = "Compose these exact statements into each existing actor role's original owning Terraform root; this state does not take ownership of those roles."
  value = {
    for arn in var.management_workspace_actor_roles : arn => {
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { AWS = "arn:aws:iam::${var.account_id}:role/${local.api_producer_name}" }
    }
  }
}
