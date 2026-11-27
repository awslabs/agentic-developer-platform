mock_provider "aws" {}
override_data {
  target = data.aws_eks_cluster.target
  values = {
    arn           = "arn:aws:eks:us-east-1:444455556666:cluster/example-target"
    name          = "example-target"
    access_config = [{ authentication_mode = "API_AND_CONFIG_MAP" }]
    vpc_config    = [{ vpc_id = "vpc-00000000000000001" }]
  }
}
override_data {
  target = data.aws_network_interface.hybrid_api_gateway[0]
  values = {
    vpc_id     = "vpc-00000000000000001"
    attachment = [{ instance_id = "i-00000000000000001" }]
  }
}
override_data {
  target = data.aws_route_table.hybrid_api["rtb-00000000000000001"]
  values = { vpc_id = "vpc-00000000000000001" }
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
run "opt_in_routes_only" {
  command = plan
  assert {
    condition     = length(aws_route.hybrid_api_return) == 0
    error_message = "Existing installations must not receive routes implicitly."
  }
}
run "explicit_host_return_route" {
  command = plan
  variables {
    hybrid_api_return_routes = {
      gateway_eni_id  = "eni-00000000000000001"
      route_table_ids = ["rtb-00000000000000001"]
      tunnel_cidrs    = ["10.100.0.4/32"]
    }
  }
  assert {
    condition = (
      length(aws_route.hybrid_api_return) == 1 &&
      aws_route.hybrid_api_return["rtb-00000000000000001|10.100.0.4/32"].network_interface_id == "eni-00000000000000001" &&
      aws_route.hybrid_api_return["rtb-00000000000000001|10.100.0.4/32"].destination_cidr_block == "10.100.0.4/32"
    )
    error_message = "Only the selected host route may target the existing gateway."
  }
}
run "refuse_shared_prefix" {
  command = plan
  variables {
    hybrid_api_return_routes = {
      gateway_eni_id  = "eni-00000000000000001"
      route_table_ids = ["rtb-00000000000000001"]
      tunnel_cidrs    = ["10.100.0.0/24"]
    }
  }
  expect_failures = [var.hybrid_api_return_routes]
}
run "refuse_foreign_gateway" {
  command = plan
  variables {
    hybrid_api_return_routes = {
      gateway_eni_id  = "eni-00000000000000001"
      route_table_ids = ["rtb-00000000000000001"]
      tunnel_cidrs    = ["10.100.0.4/32"]
    }
  }
  override_data {
    target = data.aws_network_interface.hybrid_api_gateway[0]
    values = {
      vpc_id     = "vpc-00000000000000001"
      attachment = [{ instance_id = "i-00000000000000002" }]
    }
  }
  expect_failures = [aws_route.hybrid_api_return]
}
