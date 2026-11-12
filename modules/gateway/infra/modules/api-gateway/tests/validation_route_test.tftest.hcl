mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
}

variables {
  environment            = "test"
  name_prefix            = "gateway-test"
  aws_region             = "us-east-1"
  vpc_id                 = "vpc-fixture"
  private_subnet_ids     = ["subnet-fixture"]
  internal_alb_arn       = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/fixture/abc123"
  internal_alb_dns       = "fixture.example.invalid"
  edge_provenance_secret = "fixture-provenance-01234567890123456789012345678901"
}

override_resource {
  target          = aws_apigatewayv2_vpc_link.main
  override_during = plan
  values          = { id = "fixture-link" }
}

run "validation_route_default_off" {
  command = plan
  assert {
    condition     = !contains(keys(jsondecode(aws_api_gateway_rest_api.main.body).paths), "/tools/validation")
    error_message = "Existing deployments must not gain a validation route implicitly."
  }
}

run "validation_route_uses_dedicated_iam_lambda" {
  command = plan
  variables {
    enable_codex_validation_route      = true
    codex_validation_lambda_invoke_arn = "arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/arn:aws:lambda:us-east-1:123456789012:function:validation/invocations"
  }
  assert {
    condition = (
      keys(jsondecode(aws_api_gateway_rest_api.main.body).paths["/tools/validation"]) == ["post"] &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/tools/validation"].post["x-amazon-apigateway-auth"].type == "AWS_IAM" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/tools/validation"].post.security == [{ sigv4 = [] }] &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/tools/validation"].post["x-amazon-apigateway-integration"].type == "aws_proxy" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/tools/validation"].post["x-amazon-apigateway-integration"].uri == var.codex_validation_lambda_invoke_arn &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/tools/validation"].post["x-amazon-apigateway-integration"].requestParameters["integration.request.header.X-Caller-Identity"] == "context.identity.userArn"
    )
    error_message = "Only the explicit IAM-authenticated POST may invoke validation, with verified caller identity."
  }
  assert {
    condition = (
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/agent/{proxy+}"]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].uri == "http://fixture.example.invalid/{proxy}" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/internal/{proxy+}"]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].uri == "http://fixture.example.invalid/internal/{proxy}" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/{proxy+}"]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].requestParameters["integration.request.header.X-Caller-Identity"] == "''"
    )
    error_message = "Existing human, worker and internal route targets and identity handling must remain intact."
  }
}

run "validation_route_requires_target" {
  command = plan
  variables { enable_codex_validation_route = true }
  expect_failures = [aws_api_gateway_rest_api.main]
}
