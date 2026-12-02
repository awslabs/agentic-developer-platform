mock_provider "external" {
  mock_data "external" { defaults = { result = { verified = "true" } } }
}
mock_provider "aws" {
  mock_data "aws_caller_identity" { defaults = { account_id = "123456789012" } }
  mock_data "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
  mock_data "aws_ssm_parameter" { defaults = { value = "mock" } }
  mock_resource "aws_iam_role" { defaults = { arn = "arn:aws:iam::123456789012:role/test" } }
  mock_resource "aws_iam_policy" { defaults = { arn = "arn:aws:iam::123456789012:policy/test" } }
}

variables {
  name_prefix                      = "adp-test"
  environment                      = "test"
  aws_region                       = "us-east-1"
  cluster_name                     = "adp-test-eks-cluster"
  repository                       = "aws-e/adp"
  build_project_names              = ["adp-test-gateway-build"]
  enable_smart_endpoint_deployment = true
  smart_endpoint_rds_username      = "gateway_user"
}

run "smart_endpoint_authority" {
  command = plan

  override_data {
    target = data.aws_ssm_parameter.frontend_bucket
    values = { value = "adp-test-frontend" }
  }
  override_data {
    target = data.aws_ssm_parameter.frontend_cloudfront_id
    values = { value = "E1234567890" }
  }

  assert {
    condition = jsondecode(aws_iam_role.smart_endpoint_deployment[0].assume_role_policy).Statement[0].Condition.StringEquals == {
      "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
      "token.actions.githubusercontent.com:sub" = "repo:aws-e/adp:environment:adp-smart-endpoint-deploy-test"
    }
    error_message = "Use only the dedicated protected deployment environment."
  }
  assert {
    condition     = aws_eks_access_entry.smart_endpoint_deployment[0].kubernetes_groups == toset(["adp:smart-endpoint-release"])
    error_message = "Use the named release RBAC, not cluster-admin or gateway publisher access."
  }
  assert {
    condition = alltrue([for required in [
      { sid = "Cluster", action = "eks:DescribeCluster", resource = "arn:aws:eks:us-east-1:123456789012:cluster/adp-test-eks-cluster" },
      { sid = "PlatformInputs", action = "s3:GetObject", resource = "arn:aws:s3:::adp-terraform-state-123456789012/test/platform/terraform.tfstate" },
      { sid = "EndpointState", action = "s3:PutObject", resource = "arn:aws:s3:::adp-terraform-state-123456789012/test/modules/smart-gateway-endpoint/terraform.tfstate" },
      { sid = "BuildSource", action = "s3:PutObject", resource = "arn:aws:s3:::adp-terraform-state-123456789012/codebuild/src/adp-test-smart-endpoint-image-build/*" },
      { sid = "ImageBuild", action = "codebuild:CreateProject", resource = "arn:aws:codebuild:us-east-1:123456789012:project/adp-test-smart-endpoint-image-build" },
      { sid = "ImageBuild", action = "codebuild:UpdateProject", resource = "arn:aws:codebuild:us-east-1:123456789012:project/adp-test-smart-endpoint-image-build" },
      { sid = "ImageBuild", action = "codebuild:StartBuild", resource = "arn:aws:codebuild:us-east-1:123456789012:project/adp-test-smart-endpoint-image-build" },
      { sid = "ImageBuild", action = "codebuild:BatchGetBuilds", resource = "arn:aws:codebuild:us-east-1:123456789012:project/adp-test-smart-endpoint-image-build" },
      { sid = "PassBuildRole", action = "iam:PassRole", resource = "arn:aws:iam::123456789012:role/adp-test-smart-endpoint-image-build" },
      ] : anytrue([for statement in jsondecode(aws_iam_policy.smart_endpoint_deployment_ceiling[0].policy).Statement :
      statement.Sid == required.sid && contains(statement.Action, required.action) && try(statement.Resource == required.resource, false)])
    ])
    error_message = "Terraform, build dispatch, source publication and cluster discovery must be authorized on exact resources."
  }
  assert {
    condition = alltrue([for action in ["ecr:CreateRepository", "ecr:DescribeRepositories", "ecr:DescribeImages", "ecr:GetLifecyclePolicy", "ecr:PutLifecyclePolicy"] :
      anytrue([for statement in jsondecode(aws_iam_policy.smart_endpoint_deployment_ceiling[0].policy).Statement :
        contains(statement.Action, action) && try(toset(statement.Resource) == toset([
          "arn:aws:ecr:us-east-1:123456789012:repository/smart-gateway-von",
          "arn:aws:ecr:us-east-1:123456789012:repository/smart-endpoint-reconciler"
      ]), false)])
    ])
    error_message = "Repository creation, lifecycle management and digest reads must cover exactly both endpoint images."
  }
  assert {
    condition = alltrue([for name, arn in local.smart_endpoint_roles : anytrue([
      for statement in jsondecode(aws_iam_policy.smart_endpoint_deployment_ceiling[0].policy).Statement :
      contains(statement.Action, "iam:CreateRole") && statement.Resource == arn &&
      try(statement.Condition.ArnEquals["iam:PermissionsBoundary"] == "arn:aws:iam::123456789012:policy/adp-test-smart-endpoint-${name}-ceiling", false)
    ])])
    error_message = "Every created workload role must carry its immutable operator-owned ceiling."
  }
  assert {
    condition = alltrue([for statement in jsondecode(aws_iam_policy.smart_endpoint_deployment_ceiling[0].policy).Statement :
      !anytrue([for action in statement.Action : contains([
        "iam:DeleteRolePermissionsBoundary", "iam:CreatePolicyVersion", "iam:SetDefaultPolicyVersion",
        "iam:AttachRolePolicy", "eks:CreateAccessEntry", "eks:AssociateAccessPolicy", "sts:AssumeRole", "iam:*"
      ], action)])
    ])
    error_message = "The publisher cannot remove ceilings, expand EKS authority or assume another identity."
  }
  assert {
    condition = jsondecode(aws_iam_policy.smart_endpoint_workload_ceiling["reconciler"].policy).Statement == [{
      Effect = "Allow", Action = ["rds-db:connect"], Resource = "arn:aws:rds-db:us-east-1:123456789012:dbuser:*/gateway_user"
    }]
    error_message = "The reconciler must remain database-only for the selected user."
  }
  assert {
    condition = alltrue([for statement in jsondecode(aws_iam_policy.smart_endpoint_workload_ceiling["image_build"].policy).Statement :
      alltrue([for action in statement.Action : startswith(action, "ecr:") || contains(["s3:GetObject", "s3:GetObjectVersion", "logs:CreateLogStream", "logs:PutLogEvents"], action)])
    ])
    error_message = "The build workload cannot gain IAM, database, Kubernetes or Terraform authority."
  }
  assert {
    condition = one([for statement in jsondecode(aws_iam_policy.smart_endpoint_deployment_ceiling[0].policy).Statement : statement if statement.Sid == "EndpointLock"]).Condition["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"] == [
      "adp-terraform-state-123456789012/test/modules/smart-gateway-endpoint/terraform.tfstate",
      "adp-terraform-state-123456789012/test/modules/smart-gateway-endpoint/terraform.tfstate-md5"
    ]
    error_message = "Terraform may lock only its own state and checksum."
  }
}
