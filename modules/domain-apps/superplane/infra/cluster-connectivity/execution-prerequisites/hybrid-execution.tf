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

resource "aws_iam_policy" "hybrid" {
  count = var.hybrid_execution == null ? 0 : 1
  name  = "adp-superplane-${var.connection_name}-hybrid-execution"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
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
        # AWS CreateActivation has no resource ARN. Tagging is a dependent
        # permission; request tags bind both calls to this registered workspace.
        Sid    = "CreateWorkspaceActivation", Effect = "Allow", Resource = "*"
        Action = ["ssm:CreateActivation", "ssm:AddTagsToResource"]
        Condition = {
          StringEquals = {
            "aws:RequestedRegion"                 = var.region
            "aws:RequestTag/superplane-workspace" = var.hybrid_execution.workspace_id
          }
          StringEqualsIfExists = { "aws:ResourceTag/superplane-workspace" = var.hybrid_execution.workspace_id }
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
      },
      {
        # AWS DeleteActivation supports neither resource ARNs nor resource-tag
        # conditions. The execution path verifies its recorded activation before
        # deletion; do not represent this regional permission as ARN-scoped.
        Sid       = "DeleteRecordedRegionalActivation", Effect = "Allow"
        Action    = "ssm:DeleteActivation", Resource = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = var.region } }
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
    ]
  })
  lifecycle {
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
