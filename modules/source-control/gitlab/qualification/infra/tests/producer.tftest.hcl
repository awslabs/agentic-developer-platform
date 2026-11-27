# All AWS resources are mocked; no backend or cloud operations occur.
mock_provider "aws" {
  mock_resource "aws_secretsmanager_secret" {
    defaults = {
      arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/dev/qualification/0123456789abcdef/gitlab-webhook-AbCdEf"
    }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-1:123456789012:function:adp-dev-glq-0123456789abcdef" }
  }
  mock_resource "aws_api_gateway_rest_api" {
    defaults = { execution_arn = "arn:aws:execute-api:us-east-1:123456789012:fixturehook" }
  }
}

variables {
  account_id        = "123456789012"
  aws_region        = "us-east-1"
  environment       = "dev"
  run_nonce         = "0123456789abcdef"
  source_sha        = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  lambda_zip        = "../fixture_handler.py"
  lambda_zip_sha256 = filesha256("../fixture_handler.py")
  instance          = "https://adp.example.test/gitlab"
  project_id        = 8
  human_id          = 12
  issue_iid         = 3
  expires_at        = 4102444800
  control_endpoint  = "https://fixtureedge.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent"
  queue_url         = "https://sqs.us-east-1.amazonaws.com/123456789012/adp-dev-w2-fixture-example.fifo"
  queue_arn         = "arn:aws:sqs:us-east-1:123456789012:adp-dev-w2-fixture-example.fifo"
  webhook_token     = "fictional-token-for-offline-tests-only-0123456789abcdef"
}

run "metadata_only" {
  command = plan
  assert {
    condition     = length(aws_lambda_function.producer) == 0 && length(aws_iam_role.producer) == 0 && length(aws_secretsmanager_secret_version.webhook) == 0
    error_message = "The first stage must create only an empty container, no IAM/credential version/producer."
  }
}

run "exact_producer" {
  command = apply
  variables { container_only = false }
  assert {
    condition = jsondecode(aws_iam_role_policy.producer[0].policy) == jsondecode(aws_iam_policy.boundary[0].policy) && (
      jsondecode(aws_iam_policy.boundary[0].policy).Statement[0].Resource == aws_secretsmanager_secret.webhook.arn &&
      jsondecode(aws_iam_policy.boundary[0].policy).Statement[1].Resource == var.queue_arn &&
      jsondecode(aws_iam_policy.boundary[0].policy).Statement[2].Resource == "arn:aws:execute-api:us-east-1:123456789012:fixtureedge/dev/POST/internal/v1/agent/roots/admit"
    )
    error_message = "The producer boundary and inline policy must bind only its exact secret, FIFO and fixture admission route."
  }
  assert {
    condition = (aws_lambda_permission.producer[0].principal == "apigateway.amazonaws.com" &&
      aws_lambda_permission.producer[0].source_arn == "arn:aws:execute-api:us-east-1:123456789012:fixturehook/dev/POST/gitlab" &&
    aws_lambda_permission.producer[0].source_account == var.account_id)
    error_message = "Only the exact same-account API route may invoke the Lambda."
  }
  assert {
    condition = (aws_lambda_function.producer[0].environment[0].variables.GITLAB_WEBHOOK_SECRET_ARN == aws_secretsmanager_secret.webhook.arn &&
      !contains(keys(aws_lambda_function.producer[0].environment[0].variables), "GITLAB_WEBHOOK_SECRET") &&
    !contains(keys(aws_lambda_function.producer[0].environment[0].variables), "ADP_GITLAB_AUTOMATION_TABLE"))
    error_message = "No token values or ordinary dynamic registration may enter the producer environment."
  }
}
