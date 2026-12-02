# EKS Auto Mode's AmazonEKSLoadBalancingPolicy permits only its built-in tag
# keys on CreateRule. The isolated Wave2 ALB deliberately carries additional
# ownership tags, which Auto Mode also sends when creating its listener rules.
# Keep those ownership tags and supply only the missing CreateRule permission.
# The managed policy already authorizes the associated tag-on-create AddTags.
#
# This is a baseline controller capability, not fixture deployment or operator
# access. GitLab and the fixture remain optional/default-off. Requiring another
# IAM feature switch would leave a hidden prerequisite in a fresh installation.
locals {
  fixture_listener_ownership_tags = {
    AdpFixtureEpic  = "3959"
    AdpFixtureIssue = "5836"
    Disposable      = "true"
    ManagedBy       = "w2-fixture-edge"
  }
}

resource "aws_iam_role_policy" "eks_fixture_listener_rules" {
  name = "${var.name_prefix}-policy-eks-fixture-listener-rules"
  role = aws_iam_role.eks_cluster.name

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "CreateRulesOnOwnedFixtureListeners"
      Effect   = "Allow"
      Action   = ["elasticloadbalancing:CreateRule"]
      Resource = "arn:aws:elasticloadbalancing:${data.aws_region.current.id}:${data.aws_caller_identity.current.account_id}:listener/app/*/*/*"
      Condition = {
        StringEquals = merge(
          { for key, value in local.fixture_listener_ownership_tags : "aws:RequestTag/${key}" => value },
          { for key, value in local.fixture_listener_ownership_tags : "aws:ResourceTag/${key}" => value },
          {
            "aws:PrincipalTag/eks:eks-cluster-name"          = var.cluster_name
            "aws:RequestTag/eks:eks-cluster-name"            = var.cluster_name
            "aws:ResourceTag/eks:eks-cluster-name"           = var.cluster_name
            "aws:RequestTag/AdpFixtureRun"                   = "$${aws:ResourceTag/AdpFixtureRun}"
            "aws:RequestTag/ingress.eks.amazonaws.com/stack" = "$${aws:ResourceTag/ingress.eks.amazonaws.com/stack}"
          }
        )
        StringLike = {
          # The request must preserve the existing listener's run and stack.
          # Listener resource tags use the port; rule tags append its priority.
          # Non-empty checks also prevent empty ownership variables from matching.
          "aws:ResourceTag/AdpFixtureRun"                      = "?*"
          "aws:ResourceTag/ingress.eks.amazonaws.com/stack"    = "adp-gateway/bedrockgw-w2fx-?*"
          "aws:ResourceTag/ingress.eks.amazonaws.com/resource" = "?*"
          "aws:RequestTag/ingress.eks.amazonaws.com/resource"  = "$${aws:ResourceTag/ingress.eks.amazonaws.com/resource}:?*"
        }
        "ForAllValues:StringEquals" = {
          "aws:TagKeys" = concat(sort(keys(local.fixture_listener_ownership_tags)), [
            "AdpFixtureRun",
            "eks:eks-cluster-name",
            "ingress.eks.amazonaws.com/stack",
            "ingress.eks.amazonaws.com/resource",
          ])
        }
        Null = { "aws:TagKeys" = "false" }
      }
    }]
  })
}
