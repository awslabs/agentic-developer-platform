output "gateway_id" {
  value = aws_bedrockagentcore_gateway.tools.gateway_id
}

output "execution_table_name" {
  value = "adp-tools-${var.environment}-executions"
}

output "execution_table_arn" {
  value = "arn:aws:dynamodb:${var.aws_region}:${var.aws_account_id}:table/adp-tools-${var.environment}-executions"
}

output "gateway_arn" {
  value = aws_bedrockagentcore_gateway.tools.gateway_arn
}

output "target_role_arn" {
  value = var.gateway_role_arn
}

output "gateway_url" {
  value = aws_bedrockagentcore_gateway.tools.gateway_url
}

output "caller_role_arn" {
  description = "The ADP gateway role allowed to invoke this internal tools gateway."
  value       = var.tools_facade_role_arn
}

output "kms_key_arn" {
  value = var.gateway_kms_key_arn
}

output "target_ids" {
  value = merge({ for name, target in aws_bedrockagentcore_gateway_target.tools : name => target.target_id }, length(aws_bedrockagentcore_gateway_target.credentials) > 0 ? { credentials = aws_bedrockagentcore_gateway_target.credentials[0].target_id } : {}, length(aws_bedrockagentcore_gateway_target.knowledge) > 0 ? { knowledge = aws_bedrockagentcore_gateway_target.knowledge[0].target_id } : {})
}

output "assertion_signing_key_arn" {
  description = "Asymmetric key for gateway-signed principal assertions; empty until the interceptor is configured."
  value       = var.assertion_signing_key_arn
}

output "oauth_workload_name" {
  description = "User-scoped Identity workload for ADP-managed third-party OAuth connections."
  value       = length(aws_bedrockagentcore_workload_identity.oauth_user) == 0 ? "" : aws_bedrockagentcore_workload_identity.oauth_user[0].name
}
