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
run "explicit_node_cni" {
  command = plan
  variables { node_cni_permissions = true }
  assert {
    condition     = jsondecode(aws_iam_role_policy.cni[0].policy).Statement[0].Condition.StringEquals["aws:RequestedRegion"] == var.region
    error_message = "Node-side CNI authority must be explicitly selected and regional."
  }
}
