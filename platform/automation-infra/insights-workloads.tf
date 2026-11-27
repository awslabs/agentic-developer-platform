# Operator-owned ceilings; application deployment cannot create or alter them.
# Existing role policies and attachments remain in the Insights module state.
variable "enable_insights_workload_ceilings" {
  type    = bool
  default = false
}

variable "insights_continuous_gateway_api_id" {
  type        = string
  default     = ""
  description = "Reviewed same-account REST API ID; empty leaves continuous service access disabled."
  validation {
    condition     = var.insights_continuous_gateway_api_id == "" || can(regex("^[a-z0-9]{10}$", var.insights_continuous_gateway_api_id))
    error_message = "Select an exact REST API ID; wildcards and paths are forbidden."
  }
}

output "insights_workload_ceilings" {
  value = module.insights_bootstrap.insights_workload_ceilings
}
