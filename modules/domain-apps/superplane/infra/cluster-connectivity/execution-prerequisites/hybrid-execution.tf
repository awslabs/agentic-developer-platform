# Optional permissions for the original issue agent's existing hybrid join.
# The existing CloudFormation role, node role, EKS entry and gateway retain their
# current owners. This root owns only the additional Product-role policy.
variable "hybrid_execution" {
  type = object({
    product_role_name       = string
    workspace_id            = string
    hybrid_node_role_arn    = string
    hybrid_access_entry_arn = string
    gateway_instance_id     = string
    activation_cleanup_window = optional(object({
      starts_at = string
      ends_at   = string
    }))
  })
  default = null
  validation {
    condition = var.hybrid_execution == null ? true : (
      can(regex("^ADP-Agent-[A-Za-z0-9+=,.@_-]+$", var.hybrid_execution.product_role_name)) &&
      can(regex("^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$", var.hybrid_execution.workspace_id)) &&
      can(regex("^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$", var.hybrid_execution.hybrid_node_role_arn)) &&
      can(regex("^arn:aws:eks:[a-z0-9-]+:[0-9]{12}:access-entry/[^*]+$", var.hybrid_execution.hybrid_access_entry_arn)) &&
      can(regex("^i-[a-f0-9]{17}$", var.hybrid_execution.gateway_instance_id))
    )
    error_message = "Select the existing Product role, workspace, hybrid node role/access entry and exact gateway instance."
  }
}

locals {
  activation_tag_conditions = var.hybrid_execution == null ? null : {
    StringEquals = {
      "aws:RequestedRegion"                 = var.region
      "aws:RequestTag/superplane-workspace" = var.hybrid_execution.workspace_id
    }
    Null = {
      "aws:RequestTag/superplane-org"        = "false"
      "aws:RequestTag/superplane-operation"  = "false"
      "aws:RequestTag/superplane-allocation" = "false"
      "aws:RequestTag/superplane-instance"   = "false"
    }
    "ForAllValues:StringEquals" = {
      "aws:TagKeys" = ["superplane-org", "superplane-workspace", "superplane-operation", "superplane-allocation", "superplane-instance"]
    }
  }
  activation_cleanup_window = try(var.hybrid_execution.activation_cleanup_window, null)
}

resource "aws_iam_policy" "hybrid" {
  count = var.hybrid_execution == null ? 0 : 1
  name  = "adp-superplane-${var.connection_name}-hybrid-execution"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid    = "ReadSelectedHybridIdentity", Effect = "Allow"
        Action = "iam:GetRole", Resource = var.hybrid_execution.hybrid_node_role_arn
      },
      {
        Sid       = "PassSelectedHybridRoleToSsm", Effect = "Allow"
        Action    = "iam:PassRole", Resource = var.hybrid_execution.hybrid_node_role_arn
        Condition = { StringEquals = { "iam:PassedToService" = "ssm.amazonaws.com" } }
      },
      {
        Sid    = "ReadSelectedHybridAccess", Effect = "Allow"
        Action = "eks:DescribeAccessEntry", Resource = var.hybrid_execution.hybrid_access_entry_arn
      },
      {
        Sid       = "RegionalHybridReads", Effect = "Allow", Resource = "*"
        Action    = ["ec2:DescribeInstances", "ec2:DescribeNetworkInterfaces", "ssm:DescribeActivations", "ssm:DescribeInstanceInformation", "ssm:GetCommandInvocation", "ssm:ListCommands"]
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      },
      {
        # CreateActivation has no resource ARN. Its required tagging permission
        # is separate so it cannot authorize tagging existing managed nodes.
        Sid       = "CreateWorkspaceActivation", Effect = "Allow", Resource = "*"
        Action    = "ssm:CreateActivation"
        Condition = local.activation_tag_conditions
      },
      {
        # Allow only an unresourced creation dependency; a real CreateActivation
        # verifies SSM's context. All documented direct AddTags targets have ARNs
        # (SSM, EC2, ECS); exclude those ARNs, including untagged managed nodes.
        Sid         = "TagNewActivationOnly", Effect = "Allow"
        Action      = "ssm:AddTagsToResource"
        NotResource = ["arn:aws:ssm:*:*:*", "arn:aws:ec2:*:*:*", "arn:aws:ecs:*:*:*"]
        Condition   = local.activation_tag_conditions
      },
      {
        Sid       = "DeregisterWorkspaceManagedNode", Effect = "Allow"
        Action    = "ssm:DeregisterManagedInstance"
        Resource  = "arn:aws:ssm:${var.region}:${var.account_id}:managed-instance/*"
        Condition = { StringEquals = { "ssm:resourceTag/superplane-workspace" = var.hybrid_execution.workspace_id } }
      },
      {
        Sid    = "ConfigureOnlySelectedGateway", Effect = "Allow"
        Action = "ssm:SendCommand"
        Resource = [
          "arn:aws:ssm:${var.region}::document/AWS-RunShellScript",
          "arn:aws:ec2:${var.region}:${var.account_id}:instance/${var.hybrid_execution.gateway_instance_id}"
        ]
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
      }
      ], [{
        # Install cleanup with activation creation so ordinary runs need no IAM
        # update. AWS has no per-activation ARN/tag authorization for deletion.
        # Temporary installations may still select an explicit time window.
        Sid    = "DeleteRecordedRegionalActivation", Effect = "Allow"
        Action = "ssm:DeleteActivation", Resource = "*"
        Condition = merge({
          StringEquals = { "aws:RequestedRegion" = var.region }
          }, local.activation_cleanup_window == null ? {} : {
          DateGreaterThanEquals = { "aws:CurrentTime" = local.activation_cleanup_window.starts_at }
          DateLessThan          = { "aws:CurrentTime" = local.activation_cleanup_window.ends_at }
        })
    }])
  })
  lifecycle {
    precondition {
      condition = local.activation_cleanup_window == null ? true : try(
        timecmp(local.activation_cleanup_window.ends_at, local.activation_cleanup_window.starts_at) > 0,
        false
      )
      error_message = "Activation cleanup requires valid RFC3339 timestamps with an end after the start."
    }
    precondition {
      condition = (
        startswith(var.hybrid_execution.hybrid_node_role_arn, "arn:aws:iam::${var.account_id}:role/") &&
        startswith(var.hybrid_execution.hybrid_access_entry_arn, "arn:aws:eks:${var.region}:${var.account_id}:access-entry/${var.cluster_name}/role/${var.account_id}/")
      )
      error_message = "Hybrid identity and access entry must belong to this selected account, region and cluster."
    }
  }
}

resource "aws_iam_role_policy_attachment" "hybrid" {
  count      = var.hybrid_execution == null ? 0 : 1
  role       = var.hybrid_execution.product_role_name
  policy_arn = aws_iam_policy.hybrid[0].arn
}
