mock_provider "aws" {}

variables {
  account_id         = "123456789012"
  region             = "us-east-1"
  management_cluster = "management"
  namespace          = "superplane"
  name_prefix        = "test-superplane-mgmt"
  api_role_arn       = "arn:aws:iam::123456789012:role/api-producer"
}
override_data {
  target = data.aws_eks_cluster.management
  values = {
    name                  = "management"
    arn                   = "arn:aws:eks:us-east-1:123456789012:cluster/management"
    status                = "ACTIVE"
    endpoint              = "https://management.eks.example.test"
    certificate_authority = [{ data = "dGVzdC1jYQ==" }]
    identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/TEST" }] }]
    access_config         = [{ authentication_mode = "API_AND_CONFIG_MAP" }]
  }
}
override_data {
  target = data.aws_iam_role.api
  values = { arn = "arn:aws:iam::123456789012:role/api-producer" }
}
override_data {
  target = data.aws_iam_openid_connect_provider.management
  values = { arn = "arn:aws:iam::123456789012:oidc-provider/oidc.eks.us-east-1.amazonaws.com/id/TEST" }
}
override_resource {
  target = aws_iam_role.controller
  values = {
    arn       = "arn:aws:iam::123456789012:role/test-superplane-mgmt-controller"
    unique_id = "AROACONTROLLER"
  }
}
override_resource {
  target = aws_iam_role.actor["issuer"]
  values = {
    arn       = "arn:aws:iam::123456789012:role/test-superplane-mgmt-issuer"
    unique_id = "AROAISSUER"
  }
}
override_resource {
  target = aws_iam_role.actor["projector"]
  values = {
    arn       = "arn:aws:iam::123456789012:role/test-superplane-mgmt-projector"
    unique_id = "AROAPROJECTOR"
  }
}
override_resource {
  target = aws_eks_access_entry.actor["issuer"]
  values = { access_entry_arn = "arn:aws:eks:us-east-1:123456789012:access-entry/management/role/123456789012/test-superplane-mgmt-issuer/issuer-id" }
}
override_resource {
  target = aws_eks_access_entry.actor["projector"]
  values = { access_entry_arn = "arn:aws:eks:us-east-1:123456789012:access-entry/management/role/123456789012/test-superplane-mgmt-projector/projector-id" }
}

run "only_exact_installed_identities" {
  command = apply
  assert {
    condition = jsondecode(aws_iam_role.controller.assume_role_policy).Statement == [{
      Effect    = "Allow"
      Action    = "sts:AssumeRoleWithWebIdentity"
      Principal = { Federated = data.aws_iam_openid_connect_provider.management.arn }
      Condition = { StringEquals = {
        "oidc.eks.us-east-1.amazonaws.com/id/TEST:sub" = "system:serviceaccount:superplane:superplane-credential-controller"
        "oidc.eks.us-east-1.amazonaws.com/id/TEST:aud" = "sts.amazonaws.com"
      } }
    }]
    error_message = "Only the exact installed credential-controller ServiceAccount may use IRSA."
  }
  assert {
    condition = alltrue([for role in aws_iam_role.actor : jsondecode(role.assume_role_policy).Statement == [{
      Effect = "Allow", Action = "sts:AssumeRole", Principal = { AWS = [aws_iam_role.controller.arn, var.api_role_arn] }
    }]])
    error_message = "Actors must trust only the controller and original API producer."
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.controller.policy).Statement == [{
      Effect = "Allow", Action = "sts:AssumeRole", Resource = [for role in aws_iam_role.actor : role.arn]
    }]
    error_message = "Controller may assume only its two installed actors."
  }
  assert {
    condition = alltrue([for name, policy in aws_iam_role_policy.actor : jsondecode(policy.policy).Statement == [
      { Effect = "Allow", Action = "iam:GetRole", Resource = aws_iam_role.actor[name].arn },
      { Effect = "Allow", Action = "eks:DescribeCluster", Resource = data.aws_eks_cluster.management.arn },
      { Effect = "Allow", Action = "eks:DescribeAccessEntry", Resource = aws_eks_access_entry.actor[name].access_entry_arn }
    ]])
    error_message = "Actor read permissions must pin its own role, entry and selected cluster."
  }
  assert {
    condition = alltrue([for name, entry in aws_eks_access_entry.actor :
      entry.type == "STANDARD" && entry.principal_arn == aws_iam_role.actor[name].arn &&
      toset(entry.kubernetes_groups) == toset([var.actor_groups[name]]) &&
      entry.user_name == "${var.actor_groups[name]}:{{SessionName}}"
    ])
    error_message = "Each actor requires one distinct ordinary group, without admin access policies."
  }
  assert {
    condition     = output.controller.role_id == "AROACONTROLLER" && output.actors.issuer.role_id == "AROAISSUER" && output.actors.projector.role_id == "AROAPROJECTOR" && output.target.cluster_name == "management"
    error_message = "Registration outputs must contain actual role IDs and selected target."
  }
}

run "wrong_api_account_refused" {
  command = plan
  variables { api_role_arn = "arn:aws:iam::999999999999:role/api-producer" }
  expect_failures = [var.api_role_arn]
}
run "shared_actor_group_refused" {
  command = plan
  variables { actor_groups = { issuer = "superplane:same", projector = "superplane:same" } }
  expect_failures = [var.actor_groups]
}
run "wrong_cluster_refused" {
  command = plan
  variables { management_cluster = "another-cluster" }
  expect_failures = [aws_iam_role.controller]
}
run "configmap_only_authentication_refused" {
  command = plan
  override_data {
    target = data.aws_eks_cluster.management
    values = {
      name                  = "management"
      arn                   = "arn:aws:eks:us-east-1:123456789012:cluster/management"
      status                = "ACTIVE"
      endpoint              = "https://management.eks.example.test"
      certificate_authority = [{ data = "dGVzdC1jYQ==" }]
      identity              = [{ oidc = [{ issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/TEST" }] }]
      access_config         = [{ authentication_mode = "CONFIG_MAP" }]
    }
  }
  expect_failures = [aws_iam_role.controller]
}
