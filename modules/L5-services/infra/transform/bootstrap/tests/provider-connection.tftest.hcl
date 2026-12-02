mock_provider "aws" {
  mock_data "aws_eks_cluster" {
    defaults = { endpoint = "https://example.eks.amazonaws.com", certificate_authority = [{ data = "ZXhhbXBsZQ==" }] }
  }
  mock_data "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::000000000000:role/selected-provider", name = "selected-provider" }
  }
}
mock_provider "kubernetes" {}

variables {
  aws_region       = "us-east-1"
  aws_account_id   = "000000000000"
  environment      = "example"
  worker_role_arn  = "arn:aws:iam::000000000000:role/worker"
  worker_role_name = "worker"
  executor         = null
  isolated_node_pool = {
    cluster_name       = "example-isolated"
    node_role_name     = "existing-eks-node-role"
    subnet_ids         = ["subnet-example-private"]
    security_group_ids = ["sg-example-node"]
  }
  provider_endpoint = {
    vpc_id     = "vpc-example"
    subnet_ids = ["subnet-example-private"]
    authorizations = [{
      role_arn     = "arn:aws:iam::000000000000:role/selected-provider"
      package_arns = ["arn:aws:transform-custom:us-east-1:000000000000:package/selected-definition"]
    }]
  }
}

run "endpoint_authority_does_not_implicitly_change_connection_role" {
  command = plan
  assert {
    condition     = length(aws_iam_role_policy.provider_connection) == 0
    error_message = "Connection-role permission must be separately and explicitly selected."
  }
}

run "explicit_role_allow_is_endpoint_region_and_package_scoped" {
  command = plan
  variables {
    provider_connection_policy = {
      role_name    = "selected-provider"
      package_arns = ["arn:aws:transform-custom:us-east-1:000000000000:package/selected-definition"]
    }
  }
  override_resource {
    target          = aws_vpc_endpoint.provider["selected"]
    values          = { id = "vpce-aaaaaaaaaaaaaaaaa" }
    override_during = plan
  }
  assert {
    condition = jsondecode(aws_iam_role_policy.provider_connection["selected"].policy).Statement == [
      {
        Effect   = "Allow"
        Action   = ["transform-custom:GetTransformationPackageUrl", "transform-custom:ExecuteTransformation"]
        Resource = ["arn:aws:transform-custom:us-east-1:000000000000:package/selected-definition"]
        Condition = { StringEquals = {
          "aws:RequestedRegion" = "us-east-1", "aws:SourceVpce" = "vpce-aaaaaaaaaaaaaaaaa"
        } }
      },
      {
        Effect = "Allow", Action = ["transform-custom:ConverseStream"], Resource = ["*"]
        Condition = { StringEquals = {
          "aws:RequestedRegion" = "us-east-1", "aws:SourceVpce" = "vpce-aaaaaaaaaaaaaaaaa"
        } }
      }
    ]
    error_message = "Role authority must remain constrained to the exact provider actions, packages, region and private endpoint."
  }
}

run "mismatched_role_package_is_rejected" {
  command = plan
  variables {
    provider_connection_policy = {
      role_name    = "selected-provider"
      package_arns = ["arn:aws:transform-custom:us-east-1:000000000000:package/different-definition"]
    }
  }
  expect_failures = [aws_iam_role_policy.provider_connection]
}
