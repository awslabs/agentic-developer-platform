mock_provider "aws" {}
variables {
  account_id             = "123456789012"
  region                 = "us-east-1"
  cluster_name           = "management"
  name_prefix            = "test-superplane-management"
  subnet_id              = "subnet-11111111111111111"
  gateway_ami_id         = "ami-11111111111111111"
  node_tunnel_cidr       = "10.210.0.0/24"
  pod_cidr               = "10.211.0.0/22"
  route_table_ids        = ["rtb-11111111111111111"]
  dns_security_group_ids = ["sg-11111111111111111"]
}
override_data {
  target = data.aws_eks_cluster.selected
  values = {
    arn                       = "arn:aws:eks:us-east-1:123456789012:cluster/management"
    endpoint                  = "https://management.eks.amazonaws.com"
    vpc_config                = [{ vpc_id = "vpc-11111111111111111", endpoint_private_access = true, cluster_security_group_id = "sg-22222222222222222" }]
    kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16" }]
  }
}
override_data {
  target = data.aws_vpc.selected
  values = { id = "vpc-11111111111111111", cidr_block = "10.0.0.0/16", cidr_block_associations = [] }
}
override_data {
  target = data.aws_subnet.gateway
  values = { vpc_id = "vpc-11111111111111111", map_public_ip_on_launch = true }
}
override_data {
  target = data.aws_ec2_instance_type.gateway
  values = { maximum_ipv4_addresses_per_interface = 6 }
}
override_data {
  target = data.aws_ami.gateway
  values = { architecture = "x86_64", name = "ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-20261101" }
}
override_data {
  target = data.aws_route_table.selected["rtb-11111111111111111"]
  values = { vpc_id = "vpc-11111111111111111" }
}
override_data {
  target = data.aws_security_group.dns["sg-11111111111111111"]
  values = { vpc_id = "vpc-11111111111111111" }
}

run "scoped_gateway_and_identity" {
  command = plan
  assert {
    condition     = length(aws_iam_role.aws_native_node) == 0 && length(aws_iam_instance_profile.aws_native_node) == 0 && length(aws_iam_policy.native_placement) == 0
    error_message = "AWS compute remains explicitly opt-in."
  }
  assert {
    condition     = aws_eks_access_entry.node.type == "HYBRID_LINUX" && aws_iam_role.node.name == "test-superplane-management-hybrid-node" && aws_iam_role.gateway.name == "test-superplane-management-hybrid-gateway"
    error_message = "Only new installation-specific identities may be created."
  }
  assert {
    condition     = jsondecode(aws_iam_role.node.assume_role_policy).Statement[0].Condition.ArnLike["aws:SourceArn"] == "arn:aws:ssm:us-east-1:123456789012:*" && jsondecode(aws_iam_role_policy.node.policy).Statement[0].Resource == "arn:aws:eks:us-east-1:123456789012:cluster/management"
    error_message = "Node trust and cluster reads must remain selected-account/cluster scoped."
  }
  assert {
    condition     = aws_network_interface.gateway.private_ips_count == 4 && !aws_network_interface.gateway.source_dest_check && aws_instance.gateway.metadata_options[0].http_tokens == "required"
    error_message = "Gateway must provide four aliases, forward packets and require IMDSv2."
  }
  assert {
    condition     = aws_route.pods["rtb-11111111111111111"].destination_cidr_block == "10.211.0.0/22" && alltrue([for rule in aws_vpc_security_group_ingress_rule.dns : rule.from_port == 53 && rule.to_port == 53 && rule.cidr_ipv4 == "10.211.0.0/22"])
    error_message = "Only the explicit Pod route and remote Pod DNS ingress may be added."
  }
  assert {
    condition     = length(aws_security_group.gateway.ingress) == 2 && alltrue([for rule in aws_security_group.gateway.ingress : rule.protocol == "udp" ? rule.from_port == 51820 && rule.to_port == 51820 : toset(rule.cidr_blocks) == toset(["10.0.0.0/16"])])
    error_message = "Only WireGuard transport is public; workload traffic is VPC-originated."
  }
  assert {
    condition     = length(aws_instance.gateway.user_data) <= 16384 && strcontains(aws_instance.gateway.user_data, "gzip -d")
    error_message = "Compressed bootstrap must fit the EC2 user-data bound."
  }
  assert {
    condition     = output.cilium_values.dnsPolicy == "Default" && output.cilium_values.extraVolumes[0].hostPath.path == "/run/systemd/resolve/stub-resolv.conf" && output.cilium_values.extraVolumes[0].hostPath.type == "File" && output.cilium_values.extraVolumeMounts[0].mountPath == "/etc/resolv.conf" && output.cilium_values.extraVolumeMounts[0].readOnly && !output.cilium_values.operator.hostNetwork && contains(output.cilium_values.operator.extraArgs, "--operator-api-serve-addr=0.0.0.0:9234")
    error_message = "Host-network Cilium bootstrap must use resolved's stub while the Auto Mode operator uses ordinary Pod DNS."
  }
  assert {
    condition     = output.device_plugin.spec.template.spec.nodeSelector["eks.amazonaws.com/compute-type"] == "hybrid" && strcontains(output.device_plugin.spec.template.spec.containers[0].image, "@sha256:")
    error_message = "GPU plugin must remain digest-pinned and hybrid-only."
  }
  assert {
    condition     = aws_vpc_security_group_ingress_rule.api_gateway.security_group_id == "sg-22222222222222222" && aws_vpc_security_group_ingress_rule.api_gateway.from_port == 443 && aws_vpc_security_group_ingress_rule.api_gateway.to_port == 443 && aws_vpc_security_group_ingress_rule.api_pods.cidr_ipv4 == "10.211.0.0/22" && aws_vpc_security_group_ingress_rule.api_pods.from_port == 443 && aws_vpc_security_group_ingress_rule.api_pods.to_port == 443
    error_message = "Private API grants must use only the gateway group and remote Pod prefix on443."
  }
}
run "overlap_refused" {
  command = plan
  variables { pod_cidr = "10.0.0.0/22" }
  expect_failures = [aws_network_interface.gateway]
}
run "insufficient_alias_capacity_refused" {
  command = plan
  override_data {
    target = data.aws_ec2_instance_type.gateway
    values = { maximum_ipv4_addresses_per_interface = 4 }
  }
  expect_failures = [aws_network_interface.gateway]
}
run "foreign_route_table_refused" {
  command = plan
  override_data {
    target = data.aws_route_table.selected["rtb-11111111111111111"]
    values = { vpc_id = "vpc-22222222222222222" }
  }
  expect_failures = [aws_route.pods["rtb-11111111111111111"]]
}
run "canonical_product_policy_is_exact" {
  command = plan
  variables {
    connection_name = "management-superplane"
    hybrid_execution = {
      product_role_name       = "ADP-Agent-adp-management-superplane"
      workspace_id            = "11111111-1111-4111-8111-111111111111"
      hybrid_node_role_arn    = "arn:aws:iam::123456789012:role/test-superplane-management-hybrid-node"
      hybrid_access_entry_arn = "arn:aws:eks:us-east-1:123456789012:access-entry/management/role/123456789012/test-superplane-management-hybrid-node/entry"
      gateway_instance_id     = "i-11111111111111111"
    }
  }
  assert {
    condition     = aws_iam_role_policy_attachment.hybrid[0].role == "ADP-Agent-adp-management-superplane" && jsondecode(aws_iam_policy.hybrid[0].policy).Statement[1].Resource == var.hybrid_execution.hybrid_node_role_arn && jsondecode(aws_iam_policy.hybrid[0].policy).Statement[4].Condition.StringEquals["aws:RequestTag/superplane-workspace"] == var.hybrid_execution.workspace_id && jsondecode(aws_iam_policy.hybrid[0].policy).Statement[7].Resource[1] == "arn:aws:ec2:us-east-1:123456789012:instance/i-11111111111111111"
    error_message = "Reuse only the canonical policy on the exact management Product role and original gateway/workspace."
  }
}

run "public_only_endpoint_refused" {
  command = plan
  override_data {
    target = data.aws_eks_cluster.selected
    values = {
      arn                       = "arn:aws:eks:us-east-1:123456789012:cluster/management"
      endpoint                  = "https://management.eks.amazonaws.com"
      vpc_config                = [{ vpc_id = "vpc-11111111111111111", endpoint_private_access = false }]
      kubernetes_network_config = [{ ip_family = "ipv4", service_ipv4_cidr = "172.20.0.0/16" }]
    }
  }
  expect_failures = [aws_network_interface.gateway]
}

run "native_aws_preserves_hybrid_identity" {
  command = plan
  variables {
    connection_name = "management-superplane"
    hybrid_execution = {
      product_role_name       = "ADP-Agent-example"
      workspace_id            = "11111111-1111-4111-8111-111111111111"
      hybrid_node_role_arn    = "arn:aws:iam::123456789012:role/test-superplane-management-hybrid-node"
      hybrid_access_entry_arn = "arn:aws:eks:us-east-1:123456789012:access-entry/management/role/123456789012/test-superplane-management-hybrid-node/entry"
      gateway_instance_id     = "i-11111111111111111"
    }
    aws_native_placement = {
      product_role_name         = "ADP-Agent-example"
      node_role_arn             = "arn:aws:iam::123456789012:role/test-superplane-management-aws-spot-node"
      node_instance_profile_arn = "arn:aws:iam::123456789012:instance-profile/test-superplane-management-aws-spot-node"
      image_owner_ids           = ["111122223333"]
    }
  }
  assert {
    condition     = jsondecode(aws_iam_role.aws_native_node[0].assume_role_policy).Statement[0].Principal.Service == "ec2.amazonaws.com" && jsondecode(aws_iam_role.node.assume_role_policy).Statement[0].Principal.Service == "ssm.amazonaws.com"
    error_message = "EC2 placement must not modify the existing SSM node trust."
  }
  assert {
    condition     = aws_iam_instance_profile.aws_native_node[0].name == "test-superplane-management-aws-spot-node" && aws_iam_role_policy_attachment.native_placement[0].role == "ADP-Agent-example" && length(aws_iam_policy.native_placement[0].policy) < 6144
    error_message = "Reuse the bounded canonical native policy on the selected Product role."
  }
}
run "native_cannot_borrow_another_node_role" {
  command = plan
  variables {
    connection_name = "management-superplane"
    aws_native_placement = {
      product_role_name         = "ADP-Agent-example"
      node_role_arn             = "arn:aws:iam::123456789012:role/platform-node"
      node_instance_profile_arn = "arn:aws:iam::123456789012:instance-profile/platform-node"
      image_owner_ids           = ["111122223333"]
    }
  }
  expect_failures = [aws_iam_role.aws_native_node[0]]
}
