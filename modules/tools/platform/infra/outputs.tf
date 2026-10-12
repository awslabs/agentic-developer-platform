output "gateway_id" {
  value = aws_bedrockagentcore_gateway.tools.gateway_id
}

output "execution_table_name" {
  value = aws_dynamodb_table.executions.name
}

output "execution_table_arn" {
  value = aws_dynamodb_table.executions.arn
}

output "gateway_arn" {
  value = aws_bedrockagentcore_gateway.tools.gateway_arn
}

output "gateway_url" {
  value = aws_bedrockagentcore_gateway.tools.gateway_url
}

output "caller_role_arn" {
  description = "The ADP gateway role allowed to invoke this internal tools gateway."
  value       = var.tools_facade_role_arn
}

output "kms_key_arn" {
  value = aws_kms_key.gateway.arn
}

output "target_ids" {
  value = { for name, target in aws_bedrockagentcore_gateway_target.tools : name => target.target_id }
}

output "assertion_signing_key_arn" {
  description = "Asymmetric key for gateway-signed principal assertions; empty until the interceptor is configured."
  value       = length(aws_kms_key.assertion) > 0 ? aws_kms_key.assertion[0].arn : ""
}
