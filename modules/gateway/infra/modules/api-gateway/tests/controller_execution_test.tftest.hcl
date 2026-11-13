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
  internal_alb_arn       = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/edge/abc123"
  internal_alb_dns       = "edge.example.invalid"
  edge_provenance_secret = "fixture-provenance-01234567890123456789012345678901"
}
override_resource {
  target          = aws_apigatewayv2_vpc_link.main
  override_during = plan
  values          = { id = "fixture-link" }
}
run "controller_json_is_buffered_and_preserves_routing_authentication" {
  command = plan
  variables {
    internal_plane_alb_dns = "internal.example.invalid"
    internal_plane_alb_arn = "arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/internal/def456"
    integration_timeout_ms = 900000
  }
  assert {
    condition = alltrue([
      for path in ["/internal/v1/controller-execution", "/internal/v1/controller-execution/{proxy+}"] :
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].responseTransferMode == "BUFFERED" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].timeoutInMillis == 29000
    ])
    error_message = "Bounded controller responses must use BUFFERED and a supported integration timeout."
  }
  assert {
    condition = alltrue([
      for path in keys(local.controller_execution_routes) :
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"].security == [{ sigv4 = [] }] &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-auth"].type == "AWS_IAM" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].uri == "http://internal.example.invalid${replace(path, "{proxy+}", "{proxy}")}" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].integrationTarget == var.internal_plane_alb_arn &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].connectionId == "fixture-link" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].connectionType == "VPC_LINK" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].requestParameters["integration.request.header.X-Caller-Identity"] == "context.identity.userArn" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].requestParameters["integration.request.header.X-Adp-Edge-Provenance"] == "'${var.edge_provenance_secret}'"
    ])
    error_message = "All explicit parent and controller routes must preserve internal ALB isolation, complete URL prefixes, SigV4 and edge-owned identity/provenance."
  }
  assert {
    condition = alltrue([
      for path in ["/internal/{proxy+}", "/internal/v1", "/internal/v1/{proxy+}", "/agent/{proxy+}"] :
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].responseTransferMode == "STREAM" &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].timeoutInMillis == 900000
    ])
    error_message = "Neighboring internal and model routes must keep their streaming behavior and timeout."
  }
  assert {
    condition = alltrue([
      for path in keys(local.controller_execution_routes) :
      endswith(path, "{proxy+}") ?
      jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].requestParameters["integration.request.path.proxy"] == "method.request.path.proxy" :
      !contains(keys(jsondecode(aws_api_gateway_rest_api.main.body).paths[path]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].requestParameters), "integration.request.path.proxy")
    ])
    error_message = "Only greedy routes may map the proxy path parameter."
  }
}
run "controller_respects_shorter_configured_timeout_and_legacy_alb" {
  command = plan
  variables { integration_timeout_ms = 5000 }
  assert {
    condition = (
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/internal/v1/controller-execution/{proxy+}"]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].timeoutInMillis == 5000 &&
      jsondecode(aws_api_gateway_rest_api.main.body).paths["/internal/v1/controller-execution/{proxy+}"]["x-amazon-apigateway-any-method"]["x-amazon-apigateway-integration"].uri == "http://edge.example.invalid/internal/v1/controller-execution/{proxy}"
    )
    error_message = "Buffering must not lengthen a configured timeout or remove the existing ALB fallback."
  }
}
