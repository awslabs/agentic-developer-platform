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
