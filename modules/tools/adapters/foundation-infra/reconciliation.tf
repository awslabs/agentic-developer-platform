# Readback uses the existing private observation edge and cleanup identity.
# It never obtains a user tool grant or permits replaying the original write.
locals {
  reconciliation_specifications = { for name, settings in local.reconciliation : name => {
    (local.reconciliation_route) = { post = {
      security                   = [{ sigv4 = [] }]
      "x-amazon-apigateway-auth" = { type = "AWS_IAM" }
      responses                  = { "200" = { description = "Bound Jira write readback" } }
      "x-amazon-apigateway-integration" = {
        type            = "http_proxy", httpMethod = "POST", connectionType = "VPC_LINK"
        connectionId    = settings.vpc_link_id, integrationTarget = settings.adapter_alb_arn
        uri             = "http://${data.aws_lb.observation[name].dns_name}${local.reconciliation_route}"
        timeoutInMillis = 29000, passthroughBehavior = "when_no_match"
        requestParameters = {
          # The resource policy denies all other principals on this exact path.
          "integration.request.header.X-Caller-Identity"     = "'${settings.reconciliation.role_arn}'"
          "integration.request.header.X-Adp-Edge-Provenance" = "'${random_password.observation_edge[name].result}'"
        }
      }
    } }
  } }
  reconciliation_resource_statements = { for name, settings in local.reconciliation : name => [
    {
      Effect    = "Deny", Principal = "*", Action = "execute-api:Invoke",
      Resource  = "${aws_api_gateway_rest_api.observation[name].execution_arn}/${var.environment}/POST${local.observation_route}",
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = settings.core_role_arn } }
    },
    {
      Effect    = "Deny", Principal = "*", Action = "execute-api:Invoke",
      Resource  = "${aws_api_gateway_rest_api.observation[name].execution_arn}/${var.environment}/POST${local.reconciliation_route}",
      Condition = { ArnNotEquals = { "aws:PrincipalArn" = settings.reconciliation.role_arn } }
    },
    {
      Effect   = "Allow", Principal = { AWS = settings.reconciliation.role_arn }, Action = "execute-api:Invoke",
      Resource = "${aws_api_gateway_rest_api.observation[name].execution_arn}/${var.environment}/POST${local.reconciliation_route}"
    }
  ] }
}

resource "aws_iam_role_policy" "reconciliation" {
  for_each = local.reconciliation
  name     = "adp-tool-adapter-jira-readback"
  role     = element(reverse(split("/", each.value.reconciliation.role_arn)), 0)
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect   = "Allow", Action = "execute-api:Invoke",
    Resource = "${aws_api_gateway_rest_api.observation[each.key].execution_arn}/${var.environment}/POST${local.reconciliation_route}"
  }] })
}

# The cleanup key remains owned by tools bootstrap. This grant adds only core
# verification; it does not replace that key's existing policy or signers.
resource "aws_kms_grant" "reconciliation_core" {
  for_each          = local.reconciliation
  name              = "adp-${var.environment}-jira-readback-core"
  key_id            = each.value.reconciliation.key_arn
  grantee_principal = each.value.core_role_arn
  operations        = ["Verify"]
}
