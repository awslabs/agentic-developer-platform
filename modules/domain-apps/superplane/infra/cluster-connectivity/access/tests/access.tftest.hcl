mock_provider "aws" {}
override_data {
  target = data.aws_eks_cluster.target
  values = { access_config = [{ authentication_mode = "API_AND_CONFIG_MAP" }] }
}
variables {
  region           = "us-east-1"
  account_id       = "444455556666"
  cluster_name     = "example-target"
  operator_profile = "example-owner"
  principal_arn    = "arn:aws:iam::444455556666:role/example-product"
  connection_name  = "example-link"
  kubernetes_group = "adp-superplane-registration-example"
}
run "product_role_authentication_only" {
  command = plan
  assert {
    condition     = aws_eks_access_entry.product.type == "STANDARD" && aws_eks_access_entry.product.kubernetes_groups == toset([var.kubernetes_group]) && aws_eks_access_entry.product.principal_arn == var.principal_arn
    error_message = "Map only the exact Product role to the dedicated registration group."
  }
}
run "reject_system_group" {
  command = plan
  variables { kubernetes_group = "system:masters" }
  expect_failures = [aws_eks_access_entry.product]
}
