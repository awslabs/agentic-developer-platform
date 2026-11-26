# This identity belongs to the Insights workload state. Registering it grants
# neither a Product delegation nor a collector-cell binding; those stay native.
variable "insights_controller_tenant_id" {
  type        = string
  default     = ""
  nullable    = false
  description = "Exact owning tenant for the optional Insights internal service registration. Empty preserves existing installations."
  validation {
    condition = var.insights_controller_tenant_id == "" || (
      can(regex("^[A-Za-z0-9_-]{1,255}$", var.insights_controller_tenant_id)) &&
      !startswith(var.insights_controller_tenant_id, "__")
    )
    error_message = "Select one real tenant; platform-wide and wildcard identities are not supported."
  }
}

locals {
  insights_controller_registered = var.insights_controller_tenant_id != ""
  insights_controller_id         = "${local.prefix}-controller"
}

data "aws_ssm_parameter" "insights_agent_registry" {
  count = local.insights_controller_registered ? 1 : 0
  name  = "/adp/${var.environment}/gateway/agent-registry-table"
}

data "aws_dynamodb_table" "insights_agent_registry" {
  count = local.insights_controller_registered ? 1 : 0
  name  = nonsensitive(data.aws_ssm_parameter.insights_agent_registry[0].value)
}

resource "aws_dynamodb_table_item" "insights_controller" {
  count      = local.insights_controller_registered ? 1 : 0
  table_name = data.aws_dynamodb_table.insights_agent_registry[0].name
  hash_key   = "agent_id"
  item = jsonencode({
    agent_id    = { S = local.insights_controller_id }
    agent_name  = { S = local.insights_controller_id }
    role_arn    = { S = try(aws_iam_role.service["worker-reader"].arn, "") }
    iam_role_id = { S = try(aws_iam_role.service["worker-reader"].unique_id, "") }
    org_id      = { S = var.insights_controller_tenant_id }
    team_id     = { S = "__insights__" }
    owner       = { S = "insights-terraform" }
    scope       = { S = "internal" }
    status      = { S = "active" }
    credential_scopes = { SS = [
      "internal:insights:lineage-export",
      "internal:insights:usage-export",
    ] }
  })

  lifecycle {
    precondition {
      condition     = var.worker_image != "" && var.enable_worker_repository
      error_message = "Register the controller only with the existing module-owned worker role and admitted worker repository."
    }
    precondition {
      condition = (
        data.aws_dynamodb_table.insights_agent_registry[0].arn == "arn:aws:dynamodb:${var.aws_region}:${var.aws_account_id}:table/bedrockgw-${var.environment}-agent-registry" &&
        data.aws_dynamodb_table.insights_agent_registry[0].hash_key == "agent_id" &&
        coalesce(data.aws_dynamodb_table.insights_agent_registry[0].range_key, "none") == "none"
      )
      error_message = "Gateway registry must be the exact same-account environment table keyed only by agent_id."
    }
  }
}

output "insights_controller_registration" {
  value = local.insights_controller_registered ? {
    service_id  = local.insights_controller_id
    role_arn    = try(aws_iam_role.service["worker-reader"].arn, "")
    iam_role_id = try(aws_iam_role.service["worker-reader"].unique_id, "")
    tenant_id   = var.insights_controller_tenant_id
    table_name  = data.aws_dynamodb_table.insights_agent_registry[0].name
  } : null
}
