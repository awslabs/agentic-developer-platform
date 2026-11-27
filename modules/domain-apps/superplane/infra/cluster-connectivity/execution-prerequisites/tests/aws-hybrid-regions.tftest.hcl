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
  hybrid_execution = {
    product_role_name       = "ADP-Agent-example"
    workspace_id            = "00000000-0000-4000-8000-000000000001"
    hybrid_node_role_arn    = "arn:aws:iam::444455556666:role/existing-hybrid-node"
    hybrid_access_entry_arn = "arn:aws:eks:us-east-1:444455556666:access-entry/example-target/role/444455556666/existing-hybrid-node/entry"
    gateway_instance_id     = "i-00000000000000001"
  }
}

run "absent_regions_preserve_existing_setup" {
  command = plan
  assert {
    condition     = length(aws_vpc.aws_hybrid) == 0 && length(aws_iam_policy.aws_hybrid) == 0 && length(aws_iam_role.aws_hybrid_node) == 0
    error_message = "Native and Nebius installations must not acquire regional AWS resources by default."
  }
}

run "two_compute_regions_keep_cluster_identity" {
  command = plan
  variables {
    aws_hybrid_execution = {
      product_role_name     = "ADP-Agent-example"
      ssh_source_ipv4_cidrs = ["203.0.113.10/32"]
      regions = {
        us-west-2 = {
          vpc_cidr           = "10.240.0.0/16"
          availability_zones = ["us-west-2a", "us-west-2c"]
          image_ids          = ["ami-0123456789abcdef0"]
          instance_types     = ["p5.4xlarge"]
        }
        eu-west-1 = {
          vpc_cidr           = "10.241.0.0/16"
          availability_zones = ["eu-west-1a"]
          image_ids          = ["ami-0123456789abcdef1"]
          instance_types     = ["g6.xlarge"]
        }
      }
    }
  }
  override_resource {
    override_during = plan
    target          = aws_iam_role.aws_hybrid_node[0]
    values          = { arn = "arn:aws:iam::444455556666:role/empty-hybrid-ec2" }
  }
  override_resource {
    override_during = plan
    target          = aws_iam_instance_profile.aws_hybrid_node[0]
    values          = { arn = "arn:aws:iam::444455556666:instance-profile/empty-hybrid-ec2" }
  }
  override_resource {
    override_during = plan
    target          = aws_security_group.aws_hybrid["us-west-2"]
    values          = { id = "sg-0123456789abcdef0", arn = "arn:aws:ec2:us-west-2:444455556666:security-group/sg-0123456789abcdef0" }
  }
  override_resource {
    override_during = plan
    target          = aws_security_group.aws_hybrid["eu-west-1"]
    values          = { id = "sg-0123456789abcdef1", arn = "arn:aws:ec2:eu-west-1:444455556666:security-group/sg-0123456789abcdef1" }
  }
  override_resource {
    override_during = plan
    target          = aws_subnet.aws_hybrid["us-west-2/us-west-2a"]
    values          = { arn = "arn:aws:ec2:us-west-2:444455556666:subnet/subnet-0123456789abcdef0" }
  }
  override_resource {
    override_during = plan
    target          = aws_subnet.aws_hybrid["us-west-2/us-west-2c"]
    values          = { arn = "arn:aws:ec2:us-west-2:444455556666:subnet/subnet-0123456789abcdef1" }
  }
  override_resource {
    override_during = plan
    target          = aws_subnet.aws_hybrid["eu-west-1/eu-west-1a"]
    values          = { arn = "arn:aws:ec2:eu-west-1:444455556666:subnet/subnet-0123456789abcdef2" }
  }
  assert {
    condition = (
      aws_vpc.aws_hybrid["us-west-2"].region == "us-west-2" &&
      aws_vpc.aws_hybrid["eu-west-1"].region == "eu-west-1" &&
      aws_subnet.aws_hybrid["us-west-2/us-west-2c"].cidr_block == "10.240.2.0/24" &&
      aws_subnet.aws_hybrid["eu-west-1/eu-west-1a"].cidr_block == "10.241.0.0/24" &&
      aws_eks_access_entry.node.cluster_name == "example-target"
    )
    error_message = "Compute networks must live in the selected remote regions; AZ subnet numbering and the EKS target stay stable."
  }
  assert {
    condition = alltrue([for region, policy in aws_iam_policy.aws_hybrid : (
      jsondecode(policy.policy).Statement[0].Condition.StringEquals["aws:RequestedRegion"] == region &&
      jsondecode(policy.policy).Statement[4].Condition.StringEquals["ec2:InstanceMarketType"] == "spot" &&
      jsondecode(policy.policy).Statement[4].Resource == "arn:aws:ec2:${region}:444455556666:instance/*" &&
      jsondecode(policy.policy).Statement[8].Condition.StringLike["ec2:ResourceTag/superplane-capacity"] == "sp-*" &&
      alltrue([for arn in jsondecode(policy.policy).Statement[3].Resource : startswith(arn, "arn:aws:ec2:${region}:")]) &&
      length(policy.policy) <= 6144
    )])
    error_message = "Regional launch grants must preserve Spot-only, pinned regional resources, owned cleanup and IAM document bounds."
  }
  assert {
    condition = (
      length(aws_vpc_security_group_ingress_rule.aws_hybrid_ssh) == 2 &&
      alltrue([for rule in aws_vpc_security_group_ingress_rule.aws_hybrid_ssh : rule.cidr_ipv4 == "203.0.113.10/32" && rule.from_port == 22 && rule.to_port == 22]) &&
      alltrue([for region, rule in aws_vpc_security_group_ingress_rule.aws_hybrid_self : rule.referenced_security_group_id == aws_security_group.aws_hybrid[region].id && rule.cidr_ipv4 == null && rule.cidr_ipv6 == null]) &&
      jsondecode(aws_iam_policy.hybrid[0].policy).Statement[3].Condition.StringEquals["aws:RequestedRegion"] == "us-east-1" &&
      jsondecode(aws_iam_role.aws_hybrid_node[0].assume_role_policy).Statement[0].Principal.Service == "ec2.amazonaws.com" &&
      length(aws_iam_role_policy_attachment.node) == 3 &&
      length(aws_iam_role_policy.cni) == 0
    )
    error_message = "Only SSH source hosts gain ingress, hybrid SSM stays in the EKS region, and native node permissions stay unchanged."
  }
}

run "reject_cross_region_az" {
  command = plan
  variables {
    aws_hybrid_execution = {
      product_role_name     = "ADP-Agent-example"
      ssh_source_ipv4_cidrs = ["203.0.113.10/32"]
      regions = { us-west-2 = {
        vpc_cidr  = "10.240.0.0/16", availability_zones = ["us-east-1a"],
        image_ids = ["ami-0123456789abcdef0"], instance_types = ["p5.4xlarge"]
      } }
    }
  }
  expect_failures = [var.aws_hybrid_execution]
}

run "reject_open_ssh" {
  command = plan
  variables {
    aws_hybrid_execution = {
      product_role_name     = "ADP-Agent-example"
      ssh_source_ipv4_cidrs = ["0.0.0.0/0"]
      regions = { us-west-2 = {
        vpc_cidr  = "10.240.0.0/16", availability_zones = ["us-west-2a"],
        image_ids = ["ami-0123456789abcdef0"], instance_types = ["p5.4xlarge"]
      } }
    }
  }
  expect_failures = [var.aws_hybrid_execution]
}
