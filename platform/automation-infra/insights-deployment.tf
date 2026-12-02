# Optional Insights deployment identity. Workload IAM admission stays operator-owned.
variable "enable_insights_deployment" {
  type    = bool
  default = false
}

variable "insights_evidence_kms_key_arn" {
  type        = string
  default     = ""
  description = "Existing operator-verified Insights evidence key. Key creation, tagging and key-policy changes remain operator-owned."
  validation {
    condition     = var.insights_evidence_kms_key_arn == "" || can(regex("^arn:aws:kms:[a-z0-9-]+:[0-9]{12}:key/([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}|mrk-[a-f0-9]{32})$", var.insights_evidence_kms_key_arn))
    error_message = "Supply one exact KMS key ARN, never an alias or wildcard."
  }
}

output "insights_deployment_role_arn" {
  value = module.insights_bootstrap.insights_deployment_role_arn
}
