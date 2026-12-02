# Product-owned code-review setup. Dedicated managed policy avoids consuming the
# existing connection role's aggregate inline-policy quota. No IAM/trust writes
# are delegated to Gateway or workers.
locals {
  code_review_spaces = sort(tolist(var.devops.code_review_agent_space_arns))
  code_review_tags = {
    StringEquals = {
      "aws:RequestedRegion"                 = var.aws_region
      "aws:RequestTag/adp-provider-purpose" = "devops-code-risk"
    }
    "ForAllValues:StringEquals" = { "aws:TagKeys" = ["adp-provider-purpose", "adp-provider-fingerprint"] }
    Null                        = { "aws:RequestTag/adp-provider-fingerprint" = "false" }
  }
}

resource "aws_iam_policy" "devops_code_review" {
  count = length(local.code_review_spaces) > 0 ? 1 : 0
  name  = "adp-${var.environment}-${var.connection_role_name}-devops-code-review"
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow", Action = "aidevops:ListServices", Resource = "*"
        Condition = local.region_condition
      },
      {
        Effect   = "Allow", Action = "aidevops:GetService"
        Resource = "arn:aws:aidevops:${local.regional}:service/*", Condition = local.region_condition
      },
      {
        Effect    = "Allow", Action = "aidevops:RegisterService", Resource = "*"
        Condition = local.code_review_tags
      },
      {
        Effect   = "Allow", Action = "aidevops:TagResource"
        Resource = "arn:aws:aidevops:${local.regional}:service/*", Condition = local.code_review_tags
      },
      {
        Effect   = "Allow", Action = ["aidevops:AssociateService", "aidevops:ListAssociations", "aidevops:GetAssociation"]
        Resource = local.code_review_spaces, Condition = local.region_condition
      },
      {
        Effect   = "Allow", Action = "aidevops:GetAssociation"
        Resource = [for arn in local.code_review_spaces : "${arn}/association/*"], Condition = local.region_condition
      }
    ]
  })
}

resource "aws_iam_role_policy_attachment" "devops_code_review" {
  count      = length(local.code_review_spaces) > 0 ? 1 : 0
  role       = var.connection_role_name
  policy_arn = aws_iam_policy.devops_code_review[0].arn
}
