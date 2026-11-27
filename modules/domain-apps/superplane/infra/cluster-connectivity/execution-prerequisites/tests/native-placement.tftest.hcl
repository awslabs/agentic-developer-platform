mock_provider "aws" {}
override_data {
  target = data.aws_eks_cluster.target
  values = {
    arn           = "arn:aws:eks:us-east-1:444455556666:cluster/example-target"
    name          = "example-target"
    access_config = [{ authentication_mode = "API_AND_CONFIG_MAP" }]
  }
}
variables {
  region               = "us-east-1"
  account_id           = "444455556666"
  cluster_name         = "example-target"
  operator_profile     = "example-owner"
  operator_role_arn    = "arn:aws:iam::444455556666:role/example-owner"
  connection_name      = "example-link"
  node_cni_permissions = false
}

run "native_is_opt_in" {
  command = plan
  assert {
    condition     = length(aws_iam_policy.native_placement) == 0 && length(aws_iam_role_policy_attachment.native_placement) == 0
    error_message = "Existing installations must not gain native permissions implicitly."
  }
}

run "native_uses_existing_identity_without_regional_resources" {
  command = plan
  variables {
    aws_native_placement = {
      product_role_name         = "ADP-Agent-example"
      node_role_arn             = "arn:aws:iam::444455556666:role/existing-native-node"
      node_instance_profile_arn = "arn:aws:iam::444455556666:instance-profile/existing-native-node"
      image_owner_ids           = ["111122223333"]
    }
  }
  assert {
    condition     = length(aws_iam_policy.native_placement) == 1 && length(aws_iam_role_policy_attachment.native_placement) == 1 && length(aws_vpc.aws_hybrid) == 0 && length(aws_iam_role.aws_hybrid_node) == 0
    error_message = "Native placement adds one policy and attachment, not regional VPCs or node identities."
  }
  assert {
    condition     = !strcontains(aws_iam_policy.native_placement[0].policy, "aws:RequestedRegion") && !strcontains(aws_iam_policy.native_placement[0].policy, "ec2:InstanceType") && length(aws_iam_policy.native_placement[0].policy) < 6144
    error_message = "Native policy must fit one IAM policy and let SkyPilot select AWS region and instance type."
  }
  assert {
    condition     = jsondecode(aws_iam_policy.native_placement[0].policy).Statement[1].Condition.StringEquals["ec2:Owner"] == ["111122223333"] && jsondecode(aws_iam_policy.native_placement[0].policy).Statement[4].Condition.StringEquals["ec2:InstanceMarketType"] == ["spot", "on-demand"]
    error_message = "Native launch must keep publisher constraints and permit only Spot or On-Demand."
  }
  assert {
    condition     = aws_iam_role_policy_attachment.native_placement[0].role == "ADP-Agent-example" && output.aws_native_placement_binding.instance_profile_arn == "arn:aws:iam::444455556666:instance-profile/existing-native-node"
    error_message = "Native deployment must reuse the selected product and node identities."
  }
}

run "foreign_node_identity_is_refused" {
  command = plan
  variables {
    aws_native_placement = {
      product_role_name         = "ADP-Agent-example"
      node_role_arn             = "arn:aws:iam::000000000003:role/foreign-node"
      node_instance_profile_arn = "arn:aws:iam::444455556666:instance-profile/existing-native-node"
      image_owner_ids           = ["111122223333"]
    }
  }
  expect_failures = [aws_iam_policy.native_placement[0]]
}
