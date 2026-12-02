mock_provider "aws" {}

override_data {
  target = data.aws_caller_identity.current
  values = { account_id = "123456789012" }
}

override_data {
  target = data.aws_region.current
  values = { id = "us-east-1" }
}

variables {
  environment  = "test"
  name_prefix  = "adp-test"
  cluster_name = "adp-test-eks-cluster"
}

run "fixture_rule_support_is_available_without_optional_workloads" {
  command = plan

  assert {
    condition     = aws_iam_role_policy.eks_fixture_listener_rules.role == "adp-test-role-eks-cluster"
    error_message = "Only the existing EKS cluster service role receives fixture listener support."
  }
  assert {
    condition     = length(jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement) == 1 && jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Action == ["elasticloadbalancing:CreateRule"]
    error_message = "The supplement must not grant other ELB actions, IAM editing, or operator access."
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Resource == "arn:aws:elasticloadbalancing:us-east-1:123456789012:listener/app/*/*/*"
    error_message = "Scope CreateRule to this account and region's ALB listeners, excluding other accounts and listener types."
  }
  assert {
    condition = alltrue([
      for scope in ["PrincipalTag", "RequestTag", "ResourceTag"] :
      jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.StringEquals["aws:${scope}/eks:eks-cluster-name"] == "adp-test-eks-cluster"
    ])
    error_message = "Caller session, existing listener, and requested rule must all belong to this EKS cluster."
  }
  assert {
    condition = alltrue(flatten([
      for scope in ["RequestTag", "ResourceTag"] : [
        for key, value in { AdpFixtureEpic = "3959", AdpFixtureIssue = "5836", Disposable = "true", ManagedBy = "w2-fixture-edge" } :
        jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.StringEquals["aws:${scope}/${key}"] == value
      ]
    ]))
    error_message = "Both existing listener and requested rule must carry all canonical ownership markers."
  }
  assert {
    condition = alltrue([
      jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.StringEquals["aws:RequestTag/AdpFixtureRun"] == "$${aws:ResourceTag/AdpFixtureRun}",
      jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.StringEquals["aws:RequestTag/ingress.eks.amazonaws.com/stack"] == "$${aws:ResourceTag/ingress.eks.amazonaws.com/stack}",
      jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.StringLike["aws:ResourceTag/AdpFixtureRun"] == "?*",
      jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.StringLike["aws:ResourceTag/ingress.eks.amazonaws.com/stack"] == "adp-gateway/bedrockgw-w2fx-?*",
      jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.StringLike["aws:ResourceTag/ingress.eks.amazonaws.com/resource"] == "?*",
      jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.StringLike["aws:RequestTag/ingress.eks.amazonaws.com/resource"] == "$${aws:ResourceTag/ingress.eks.amazonaws.com/resource}:?*",
    ])
    error_message = "A caller cannot relabel an ordinary listener, cross fixture runs/stacks, or attach a rule to another listener port."
  }
  assert {
    condition = (
      toset(jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition["ForAllValues:StringEquals"]["aws:TagKeys"]) == toset([
        "AdpFixtureEpic", "AdpFixtureIssue", "AdpFixtureRun", "Disposable", "ManagedBy",
        "eks:eks-cluster-name", "ingress.eks.amazonaws.com/stack", "ingress.eks.amazonaws.com/resource",
      ]) && jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.Null["aws:TagKeys"] == "false"
    )
    error_message = "Unknown tag keys and an absent tag set must not receive the supplemental allowance."
  }
  assert {
    condition     = length(aws_iam_role_policy_attachment.eks_cluster_policy) == 5 && contains(keys(aws_iam_role_policy_attachment.eks_cluster_policy), "arn:aws:iam::aws:policy/AmazonEKSLoadBalancingPolicy")
    error_message = "Preserve the existing managed policies; the narrow supplement must not replace Auto Mode permissions."
  }
}

run "another_cluster_is_bound_to_its_own_scope" {
  command = plan
  variables {
    name_prefix  = "adp-other"
    cluster_name = "adp-other-eks-cluster"
  }
  override_data {
    target = data.aws_caller_identity.current
    values = { account_id = "210987654321" }
  }
  override_data {
    target = data.aws_region.current
    values = { id = "eu-west-1" }
  }
  assert {
    condition     = jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Resource == "arn:aws:elasticloadbalancing:eu-west-1:210987654321:listener/app/*/*/*"
    error_message = "The policy must derive account and region from the current provider, not a qualification environment."
  }
  assert {
    condition = alltrue([
      for scope in ["PrincipalTag", "RequestTag", "ResourceTag"] :
      jsondecode(aws_iam_role_policy.eks_fixture_listener_rules.policy).Statement[0].Condition.StringEquals["aws:${scope}/eks:eks-cluster-name"] == "adp-other-eks-cluster"
    ])
    error_message = "No original cluster identity may leak into a different installation."
  }
}
