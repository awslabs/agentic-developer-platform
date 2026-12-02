# The gateway advertises controls only after this setting is provisioned and
# rendered. Worker listeners, signed authority and capabilities remain separate.
variable "feature_agent_control_enabled" {
  description = "Expose authenticated live run controls. Normal installations enable them; explicit false is retained across upgrades. Commands still require the owning human, tenant, signed authority and an available worker capability."
  type        = bool
  default     = true
}

resource "aws_ssm_parameter" "feature_agent_control" {
  name  = "/adp/${var.environment}/gateway/feature-agent-control"
  type  = "String"
  value = tostring(var.feature_agent_control_enabled)
}
