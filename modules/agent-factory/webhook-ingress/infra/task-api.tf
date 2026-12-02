locals {
  task_api_admit_arn = "arn:aws:execute-api:${var.aws_region}:${local.account_id}:${local.work_claim_gateway[0]}/${local.work_claim_gateway[2]}/POST/internal/v1/tasks/admit"
}

# Internal human Tasks (including flow supervision) are a core installation
# selection. Selection alone never opens admission; the canonical installer
# computes readiness after applying and checking the original runtime owners.
variable "internal_human_tasks_enabled" {
  type        = bool
  default     = true
  description = "Install internal human Task execution by default. An explicit false is retained as an operator hold; it does not alter external Task ingress."
}

variable "internal_human_tasks_admission_ready" {
  type        = bool
  default     = false
  description = "Installer-computed internal Task readiness. Set only after live storage, consumers, identity and gateway checks; never an external M2M grant."
}

variable "internal_task_artifact_bucket_name" {
  type        = string
  default     = ""
  description = "Existing private artifact bucket selected from its original Terraform owner by the full installer. Only tasks/ access is granted by gateway Terraform."
}

resource "aws_iam_role_policy" "lambda_task_api_admission" {
  count = var.task_api_admission_enabled ? 1 : 0
  name  = "${local.name_prefix}-policy-task-api-admission"
  role  = aws_iam_role.lambda_execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["execute-api:Invoke"]
      Resource = [local.task_api_admit_arn]
    }]
  })

  lifecycle {
    precondition {
      condition     = local.work_claim_gateway[1] == var.aws_region
      error_message = "The Task API admission endpoint must be the gateway in this deployment region."
    }
  }
}
