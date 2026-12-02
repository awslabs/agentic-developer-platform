resource "aws_ssm_parameter" "gitlab_flow_enabled" {
  name  = "/adp/${var.environment}/gateway/gitlab-flow-enabled"
  type  = "String"
  value = tostring(var.orchestration_gitlab_flow_enabled)
}

variable "gitlab_automation_table" {
  description = "Registry owned by the GitLab automation module; empty preserves manual registration."
  type        = string
  default     = ""
}
