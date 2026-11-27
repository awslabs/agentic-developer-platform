# Provisioned and owned by modules/source-control/gitlab/automation/infra.
variable "gitlab_automation_table" {
  type    = string
  default = ""
}
variable "gitlab_automation_instance" {
  type    = string
  default = ""
  validation {
    condition     = var.gitlab_automation_table == "" || startswith(var.gitlab_automation_instance, "https://")
    error_message = "Automatic GitLab registration requires the deployed instance URL."
  }
}

variable "gitlab_legacy_webhook_secret_enabled" {
  description = "Retain shared-token GitLab webhook configuration. Native Product registrations use their owned registry and do not need this secret."
  type        = bool
  default     = true
}

locals {
  gitlab_legacy_secret_enabled = var.gitlab_webhook_enabled && var.gitlab_legacy_webhook_secret_enabled
}
