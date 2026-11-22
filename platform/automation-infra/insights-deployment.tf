# Optional Insights deployment identity. Workload IAM admission stays operator-owned.
variable "enable_insights_deployment" {
  type    = bool
  default = false
}

resource "aws_iam_role" "insights_deployment" {
  count = var.enable_insights_deployment ? 1 : 0
  name  = "${var.name_prefix}-insights-trusted-deployment"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Allow", Action = "sts:AssumeRoleWithWebIdentity",
    Principal = { Federated = data.aws_iam_openid_connect_provider.github.arn },
    Condition = { StringEquals = {
      "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com",
      "token.actions.githubusercontent.com:sub" = "repo:${var.repository}:environment:adp-insights-deploy-${var.environment}"
    } }
  }] })
}

resource "aws_iam_role_policy" "insights_deployment" {
  count = var.enable_insights_deployment ? 1 : 0
  role  = aws_iam_role.insights_deployment[0].id
  name  = "insights-module-deployment"
  # The operator's bootstrap-ci output and Terraform use the same policy.
  # It grants no IAM mutations, PassRole, source credentials or platform writes.
  policy = templatefile("${path.module}/../../modules/insights/deployment-policy.json.tftpl", {
    environment    = var.environment
    region         = var.aws_region
    aws_account_id = data.aws_caller_identity.current.account_id
  })
}

resource "aws_eks_access_entry" "insights_deployment" {
  count         = var.enable_insights_deployment ? 1 : 0
  cluster_name  = var.cluster_name
  principal_arn = aws_iam_role.insights_deployment[0].arn
  type          = "STANDARD"
}

resource "aws_eks_access_policy_association" "insights_deployment" {
  count         = var.enable_insights_deployment ? 1 : 0
  cluster_name  = var.cluster_name
  principal_arn = aws_eks_access_entry.insights_deployment[0].principal_arn
  policy_arn    = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
  access_scope {
    type       = "namespace"
    namespaces = ["adp-insights"]
  }
}

output "insights_deployment_role_arn" {
  value = try(aws_iam_role.insights_deployment[0].arn, null)
}
