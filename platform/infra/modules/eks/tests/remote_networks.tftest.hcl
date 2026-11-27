# Routine upgrades retain remote networks; explicit inputs remain authoritative.
mock_provider "aws" {}
mock_provider "kubernetes" {}
mock_provider "tls" {}

variables {
  environment             = "dev"
  name_prefix             = "adp-dev"
  vpc_id                  = "vpc-00000000000000000"
  private_subnet_ids      = ["subnet-00000000000000001", "subnet-00000000000000002"]
  eks_security_group_id   = "sg-00000000000000000"
  eks_cluster_role_arn    = "arn:aws:iam::123456789012:role/adp-dev-role-eks-cluster"
  node_group_role_arn     = "arn:aws:iam::123456789012:role/adp-dev-role-eks-node-group"
  eks_public_access_cidrs = ["10.0.0.0/8"]
}

# The mock EKS cluster returns an empty identity list, which the OIDC locals and
# IRSA trust policies index into. Same shim the gateway_ssm_read test uses.
override_resource {
  target = aws_eks_cluster.main
  values = {
    identity = [{
      oidc = [{
        issuer = "https://oidc.eks.us-east-1.amazonaws.com/id/EXAMPLED539D4633E53DE1B716D3041E"
      }]
    }]
    certificate_authority = [{
      data = "TFNUQVJUQ0VSVElGSUNBVEU="
    }]
  }
}

override_data {
  target = data.tls_certificate.cluster
  values = {
    certificates = [{
      sha1_fingerprint = "0123456789abcdef0123456789abcdef01234567"
    }]
  }
}


override_data {
  target = data.aws_eks_cluster.capacity_existing
  values = {
    vpc_config = [{ vpc_id = "vpc-00000000000000000" }]
    remote_network_config = [{
      remote_node_networks = [{ cidrs = ["10.210.0.0/24"] }]
      remote_pod_networks  = [{ cidrs = ["10.211.0.0/22"] }]
    }]
  }
}

run "fresh_install_omits_remote_networks" {
  command = plan
  assert {
    condition     = length(aws_eks_cluster.main.remote_network_config) == 0
    error_message = "Fresh default installs must not acquire remote networks."
  }
}

run "existing_cluster_retains_both_ranges" {
  command = plan
  variables { capacity_existing_cluster = "adp-dev-eks-cluster" }
  assert {
    condition = (
      aws_eks_cluster.main.remote_network_config[0].remote_node_networks[0].cidrs == toset(["10.210.0.0/24"]) &&
      aws_eks_cluster.main.remote_network_config[0].remote_pod_networks[0].cidrs == toset(["10.211.0.0/22"])
    )
    error_message = "An unrelated update must retain the live remote node and Pod networks."
  }
}

run "explicit_input_overrides_existing_ranges" {
  command = plan
  variables {
    capacity_existing_cluster = "adp-dev-eks-cluster"
    remote_network_config = {
      remote_node_cidrs = ["10.220.0.0/24"]
      remote_pod_cidrs  = ["10.221.0.0/22"]
    }
  }
  assert {
    condition = (
      aws_eks_cluster.main.remote_network_config[0].remote_node_networks[0].cidrs == toset(["10.220.0.0/24"]) &&
      aws_eks_cluster.main.remote_network_config[0].remote_pod_networks[0].cidrs == toset(["10.221.0.0/22"])
    )
    error_message = "Explicit application outputs must reach the owning EKS resource."
  }
}

run "explicit_empty_removes_remote_networks" {
  command = plan
  variables {
    capacity_existing_cluster = "adp-dev-eks-cluster"
    remote_network_config     = { remote_node_cidrs = [], remote_pod_cidrs = [] }
  }
  assert {
    condition     = length(aws_eks_cluster.main.remote_network_config) == 0
    error_message = "Only an explicit empty input requests removal from an existing cluster."
  }
}
