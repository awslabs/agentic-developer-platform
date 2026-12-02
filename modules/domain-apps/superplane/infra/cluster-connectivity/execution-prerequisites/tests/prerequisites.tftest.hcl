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
run "native_node_only" {
  command = plan
  assert {
    condition     = length(aws_iam_policy.hybrid) == 0
    error_message = "Hybrid permissions must remain opt-in."
  }
  assert {
    condition     = aws_eks_access_entry.node.type == "EC2_LINUX" && length(aws_iam_role_policy.cni) == 0 && output.execution_ready == false
    error_message = "Setup must not grant administrator access or claim execution readiness."
  }
  assert {
    condition     = jsondecode(aws_iam_role.node.assume_role_policy).Statement[0].Principal.Service == "ec2.amazonaws.com"
    error_message = "Only EC2 may assume the node role."
  }
  assert {
    condition = (
      sha256(aws_ssm_document.node["SuperplaneNativeBootstrapV1"].content) == "713251aa8f03460574adb4b714ffad49257647ba9f8f4a5a64d20c7ace2103c5" &&
      sha256(aws_ssm_document.node["SuperplaneNodeProbeV1"].content) == "f2ac395dc4b1d64cf3b4b52a829a4f68dc1f6c58909028d1e08e1e62ad8cd3fe"
    )
    error_message = "Install only the exact maintained native bootstrap and probe documents."
  }
}

run "existing_hybrid_identity_only" {
  command = plan
  variables {
    hybrid_execution = {
      product_role_name       = "ADP-Agent-example"
      workspace_id            = "00000000-0000-4000-8000-000000000001"
      hybrid_node_role_arn    = "arn:aws:iam::444455556666:role/existing-hybrid-node"
      hybrid_access_entry_arn = "arn:aws:eks:us-east-1:444455556666:access-entry/example-target/role/444455556666/existing-hybrid-node/entry"
      gateway_instance_id     = "i-00000000000000001"
    }
  }
  assert {
    condition = (
      aws_iam_role_policy_attachment.hybrid[0].role == "ADP-Agent-example" &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[1].Resource == var.hybrid_execution.hybrid_node_role_arn &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[1].Condition.StringEquals["iam:PassedToService"] == "ssm.amazonaws.com" &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[2].Resource == var.hybrid_execution.hybrid_access_entry_arn &&
      toset(jsondecode(aws_iam_policy.hybrid[0].policy).Statement[7].Resource) == toset([
        "arn:aws:ssm:us-east-1::document/AWS-RunShellScript",
        "arn:aws:ec2:us-east-1:444455556666:instance/i-00000000000000001"
      ])
    )
    error_message = "Hybrid execution must select one existing node role, access entry and gateway, without generic host command authority."
  }
  assert {
    condition = (
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[4].Condition.StringEquals["aws:RequestTag/superplane-workspace"] == var.hybrid_execution.workspace_id &&
      toset(jsondecode(aws_iam_policy.hybrid[0].policy).Statement[5].NotResource) == toset(["arn:aws:ssm:*:*:*", "arn:aws:ec2:*:*:*", "arn:aws:ecs:*:*:*"]) &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[6].Condition.StringEquals["ssm:resourceTag/superplane-workspace"] == var.hybrid_execution.workspace_id &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[5].Condition.StringEquals["aws:RequestedRegion"] == var.region
    )
    error_message = "Activation tags and managed-node cleanup must bind the workspace; unsupported activation ARN scoping must not be invented."
  }
  assert {
    condition = (
      length(jsondecode(aws_iam_policy.hybrid[0].policy).Statement) == 9 &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[8].Sid == "DeleteRecordedRegionalActivation" &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[8].Effect == "Allow" &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[8].Action == "ssm:DeleteActivation" &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[8].Resource == "*" &&
      keys(jsondecode(aws_iam_policy.hybrid[0].policy).Statement[8].Condition) == ["StringEquals"] &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[8].Condition.StringEquals["aws:RequestedRegion"] == var.region
    )
    error_message = "Hybrid setup must include regional activation cleanup without a per-run expiry or additional IAM actions."
  }
}

run "reject_foreign_hybrid_identity" {
  command = plan
  variables {
    hybrid_execution = {
      product_role_name       = "ADP-Agent-example"
      workspace_id            = "00000000-0000-4000-8000-000000000001"
      hybrid_node_role_arn    = "arn:aws:iam::000000000000:role/foreign-node"
      hybrid_access_entry_arn = "arn:aws:eks:us-east-1:444455556666:access-entry/example-target/role/444455556666/existing-hybrid-node/entry"
      gateway_instance_id     = "i-00000000000000001"
    }
  }
  expect_failures = [aws_iam_policy.hybrid]
}
run "explicit_node_cni" {
  command = plan
  variables { node_cni_permissions = true }
  assert {
    condition     = jsondecode(aws_iam_role_policy.cni[0].policy).Statement[0].Condition.StringEquals["aws:RequestedRegion"] == var.region
    error_message = "Node-side CNI authority must be explicitly selected and regional."
  }
}
run "scoped_spot_execution" {
  command = plan
  variables {
    spot_execution = {
      product_role_name      = "ADP-Agent-example"
      management_oidc_issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
      ssh_source_ipv4_cidrs  = ["203.0.113.10/32"]
      image_ids              = ["ami-0123456789abcdef0"]
      subnet_ids             = ["subnet-0123456789abcdef0"]
      instance_types         = ["g4dn.xlarge"]
    }
  }
  override_data {
    target = data.aws_eks_cluster.target
    values = {
      arn           = "arn:aws:eks:us-east-1:444455556666:cluster/example-target"
      name          = "example-target"
      access_config = [{ authentication_mode = "API_AND_CONFIG_MAP" }]
      vpc_config    = [{ vpc_id = "vpc-0123456789abcdef0", cluster_security_group_id = "sg-0123456789abcdef0", subnet_ids = ["subnet-0123456789abcdef0"] }]
    }
  }
  override_resource {
    override_during = plan
    target          = aws_iam_role.node
    values          = { arn = "arn:aws:iam::444455556666:role/selected-node" }
  }
  override_resource {
    override_during = plan
    target          = aws_iam_instance_profile.node
    values          = { arn = "arn:aws:iam::444455556666:instance-profile/selected-node" }
  }
  override_resource {
    override_during = plan
    target          = aws_eks_access_entry.node
    values          = { access_entry_arn = "arn:aws:eks:us-east-1:444455556666:access-entry/example-target/role/444455556666/selected-node/uuid" }
  }
  override_resource {
    override_during = plan
    target          = aws_security_group.spot[0]
    values          = { id = "sg-0123456789abcdef1", arn = "arn:aws:ec2:us-east-1:444455556666:security-group/sg-0123456789abcdef1" }
  }
  assert {
    condition = (
      aws_iam_role_policy.spot[0].role == "ADP-Agent-example" &&
      jsondecode(aws_iam_role_policy.spot[0].policy).Statement[2].Resource == "arn:aws:iam::444455556666:role/selected-node" &&
      jsondecode(aws_iam_role_policy.spot[0].policy).Statement[2].Condition.StringEquals["iam:PassedToService"] == "ec2.amazonaws.com" &&
      jsondecode(aws_iam_role_policy.spot[0].policy).Statement[5].Condition.StringEquals["ec2:InstanceMarketType"] == "spot"
    )
    error_message = "Execution must remain scoped to the connected Product role, node identity and Spot requests."
  }
  assert {
    condition = (
      length(aws_vpc_security_group_ingress_rule.spot_ssh) == 1 &&
      aws_vpc_security_group_ingress_rule.spot_ssh["203.0.113.10/32"].cidr_ipv4 == "203.0.113.10/32" &&
      aws_vpc_security_group_ingress_rule.spot_ssh["203.0.113.10/32"].from_port == 22 &&
      aws_vpc_security_group_ingress_rule.spot_api[0].from_port == 443
    )
    error_message = "SSH must use only selected source hosts and cluster ingress only HTTPS."
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_role_policy.spot[0].policy).Statement : (
        statement.Effect == "Allow" && statement.Action == "ec2:CreateTags" &&
        statement.Resource == "arn:aws:ec2:us-east-1:444455556666:instance/*" &&
        statement.Condition.StringLike["ec2:ResourceTag/superplane-capacity"] == "sp-*" &&
        statement.Condition.StringEquals["aws:RequestTag/superplane-capacity"] == "$${aws:ResourceTag/superplane-capacity}" &&
        toset(statement.Condition["ForAllValues:StringEquals"]["aws:TagKeys"]) == toset([
          "Name", "ray-cluster-name", "ray-node-type", "skypilot-cluster-name", "skypilot-user", "skypilot-head-node",
          "superplane-binding-version", "superplane-profile", "superplane-max-gpus-per-node", "superplane-image",
          "superplane-capacity", "superplane-approved-regions", "superplane-vpc", "superplane-subnets",
          "superplane-region", "superplane-account", "superplane-disk-gb", "superplane-spot-only",
          "superplane-security-group", "superplane-node-count"
        ])
      ) if statement.Sid == "TagOwnedSkyPilotHead"
      ]) && length([
      for statement in jsondecode(aws_iam_role_policy.spot[0].policy).Statement : statement.Sid
      if statement.Sid == "TagOwnedSkyPilotHead"
    ]) == 1
    error_message = "Head tagging must preserve capacity ownership and allow only the reviewed SkyPilot tag keys on selected-account instances."
  }
}

run "additional_gateway_interface_only" {
  command = plan
  variables {
    hybrid_execution = {
      product_role_name       = "ADP-Agent-example"
      workspace_id            = "00000000-0000-4000-8000-000000000001"
      hybrid_node_role_arn    = "arn:aws:iam::444455556666:role/existing-hybrid-node"
      hybrid_access_entry_arn = "arn:aws:eks:us-east-1:444455556666:access-entry/example-target/role/444455556666/existing-hybrid-node/entry"
      gateway_instance_id     = "i-00000000000000001"
    }
    hybrid_gateway_interface = {
      source_eni_id = "eni-00000000000000001"
      addresses     = ["10.0.0.20", "10.0.0.21"]
      device_index  = 1
    }
  }
  override_data {
    target = data.aws_network_interface.hybrid_gateway_source[0]
    values = {
      subnet_id       = "subnet-00000000000000001"
      security_groups = ["sg-00000000000000001"]
      attachment      = [{ instance_id = "i-00000000000000001", device_index = 0, attachment_id = "eni-attach-example", instance_owner_id = "444455556666", network_card_index = 0 }]
    }
  }
  assert {
    condition = (
      aws_network_interface.hybrid_gateway[0].subnet_id == "subnet-00000000000000001" &&
      aws_network_interface.hybrid_gateway[0].security_groups == toset(["sg-00000000000000001"]) &&
      aws_network_interface.hybrid_gateway[0].private_ips == toset(["10.0.0.20", "10.0.0.21"]) &&
      aws_network_interface.hybrid_gateway[0].source_dest_check == false &&
      aws_network_interface_attachment.hybrid_gateway[0].instance_id == "i-00000000000000001" &&
      aws_network_interface_attachment.hybrid_gateway[0].device_index == 1
    )
    error_message = "Only the new interface must use the selected gateway's existing subnet/security groups and two explicit addresses."
  }
}

run "four_slot_gateway_interface" {
  command = plan
  variables {
    hybrid_execution = {
      product_role_name       = "ADP-Agent-example"
      workspace_id            = "00000000-0000-4000-8000-000000000001"
      hybrid_node_role_arn    = "arn:aws:iam::444455556666:role/existing-hybrid-node"
      hybrid_access_entry_arn = "arn:aws:eks:us-east-1:444455556666:access-entry/example-target/role/444455556666/existing-hybrid-node/entry"
      gateway_instance_id     = "i-00000000000000001"
    }
    hybrid_gateway_interface = {
      source_eni_id = "eni-00000000000000001"
      addresses     = ["10.0.0.20", "10.0.0.21", "10.0.0.22", "10.0.0.23"]
      device_index  = 1
    }
  }
  override_data {
    target = data.aws_network_interface.hybrid_gateway_source[0]
    values = {
      subnet_id       = "subnet-00000000000000001"
      security_groups = ["sg-00000000000000001"]
      attachment      = [{ instance_id = "i-00000000000000001", device_index = 0, attachment_id = "eni-attach-example", instance_owner_id = "444455556666", network_card_index = 0 }]
    }
  }
  assert {
    condition = (
      aws_network_interface.hybrid_gateway[0].subnet_id == "subnet-00000000000000001" &&
      aws_network_interface.hybrid_gateway[0].security_groups == toset(["sg-00000000000000001"]) &&
      aws_network_interface.hybrid_gateway[0].private_ips == toset(["10.0.0.20", "10.0.0.21", "10.0.0.22", "10.0.0.23"]) &&
      aws_network_interface.hybrid_gateway[0].source_dest_check == false &&
      aws_network_interface_attachment.hybrid_gateway[0].instance_id == "i-00000000000000001" &&
      aws_network_interface_attachment.hybrid_gateway[0].device_index == 1
    )
    error_message = "Only the new interface must use the selected gateway's existing subnet/security groups and four explicit addresses."
  }
}

run "bounded_activation_cleanup" {
  command = plan
  variables {
    hybrid_execution = {
      product_role_name         = "ADP-Agent-example"
      workspace_id              = "00000000-0000-4000-8000-000000000001"
      hybrid_node_role_arn      = "arn:aws:iam::444455556666:role/existing-hybrid-node"
      hybrid_access_entry_arn   = "arn:aws:eks:us-east-1:444455556666:access-entry/example-target/role/444455556666/existing-hybrid-node/entry"
      gateway_instance_id       = "i-00000000000000001"
      activation_cleanup_window = { starts_at = "2026-01-01T12:00:00Z", ends_at = "2026-01-01T14:00:00Z" }
    }
  }
  assert {
    condition = alltrue([
      for statement in jsondecode(aws_iam_policy.hybrid[0].policy).Statement :
      statement.Sid != "DeleteRecordedRegionalActivation" ? true : (
        statement.Resource == "*" &&
        statement.Condition.StringEquals["aws:RequestedRegion"] == var.region &&
        statement.Condition.DateGreaterThanEquals["aws:CurrentTime"] == "2026-01-01T12:00:00Z" &&
        statement.Condition.DateLessThan["aws:CurrentTime"] == "2026-01-01T14:00:00Z"
      )
    ]) && contains([for statement in jsondecode(aws_iam_policy.hybrid[0].policy).Statement : statement.Sid], "DeleteRecordedRegionalActivation")
    error_message = "Activation deletion must be limited to the exact reviewed region and time window."
  }
}

run "reject_reversed_cleanup_window" {
  command = plan
  variables {
    hybrid_execution = {
      product_role_name         = "ADP-Agent-example"
      workspace_id              = "00000000-0000-4000-8000-000000000001"
      hybrid_node_role_arn      = "arn:aws:iam::444455556666:role/existing-hybrid-node"
      hybrid_access_entry_arn   = "arn:aws:eks:us-east-1:444455556666:access-entry/example-target/role/444455556666/existing-hybrid-node/entry"
      gateway_instance_id       = "i-00000000000000001"
      activation_cleanup_window = { starts_at = "2026-01-01T14:00:00Z", ends_at = "2026-01-01T12:00:00Z" }
    }
  }
  expect_failures = [aws_iam_policy.hybrid]
}
