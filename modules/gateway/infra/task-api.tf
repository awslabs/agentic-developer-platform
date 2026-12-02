# Additive Task API prerequisites; preparation does not enable admission/workers.
variable "task_api_prerequisites_enabled" {
  type        = bool
  default     = false
  description = "Prepare the gateway-only Task API policy after reviewing exact shared table/bucket bindings."
}

variable "task_api_artifact_bucket_name" {
  type        = string
  default     = ""
  description = "Existing encrypted private artifact bucket; Task API uses only its tasks/ prefix."
}

locals {
  task_api_base_policy = jsondecode(templatefile("${path.module}/policies/task-api.json.tftpl", {
    request_table_arn   = "arn:${data.aws_partition.current.partition}:dynamodb:${var.aws_region}:${data.aws_caller_identity.current.account_id}:table/${local.worker_events_table}"
    authority_table_arn = "arn:${data.aws_partition.current.partition}:dynamodb:${var.aws_region}:${data.aws_caller_identity.current.account_id}:table/adp-${var.environment}-agent-authority"
    artifact_bucket_arn = "arn:${data.aws_partition.current.partition}:s3:::${var.task_api_artifact_bucket_name}"
    dynamodb_key_arn    = local.worker_events_key
    region              = var.aws_region
    account_id          = data.aws_caller_identity.current.account_id
  }))
  task_api_policy = jsonencode(merge(local.task_api_base_policy, {
    Statement = concat(local.task_api_base_policy.Statement, var.task_api_runtime_bindings.validation_table_name != "" ? [jsondecode(templatefile("${path.module}/policies/task-validation-inventory.json.tftpl", {
      validation_table_arn = "arn:${data.aws_partition.current.partition}:dynamodb:${var.aws_region}:${data.aws_caller_identity.current.account_id}:table/${var.task_api_runtime_bindings.validation_table_name}"
    }))] : [])
  }))
}

resource "aws_iam_policy" "gateway_task_api" {
  count       = var.task_api_prerequisites_enabled ? 1 : 0
  name        = "adp-${var.environment}-policy-gateway-task-api"
  description = "Task records, exact sparse work index, protected grants and tasks/ artifact objects"
  policy      = local.task_api_policy

  lifecycle {
    precondition {
      condition     = var.task_api_artifact_bucket_name != "" && local.worker_events_table != "" && local.worker_events_key != ""
      error_message = "Task API preparation requires real artifact bucket, request-table and DynamoDB KMS bindings."
    }
  }
}

resource "aws_iam_role_policy_attachment" "gateway_task_api" {
  count      = var.task_api_prerequisites_enabled ? 1 : 0
  role       = local.gateway_service_irsa_role_name
  policy_arn = aws_iam_policy.gateway_task_api[0].arn
}

variable "task_api_flags" {
  type = object({
    admission = optional(bool, false)
    read      = optional(bool, false)
    worker    = optional(bool, false)
    recovery  = optional(bool, false)
  })
  default     = {}
  description = "Explicit operator rollout gates; all remain off during prerequisite preparation."
}

variable "task_api_runtime_bindings" {
  type = object({
    queue_url                = optional(string, "")
    admission_producer_roles = optional(set(string), [])
    dispatch_producer_roles  = optional(set(string), [])
    recovery_producer_roles  = optional(set(string), [])
    qualification_id         = optional(string, "")
    worker_image_digests     = optional(set(string), [])
    worker_service_account   = optional(string, "agent-scaledjob-sa")
    validation_table_name    = optional(string, "")
  })
  default     = {}
  description = "Optional durable bindings for the existing Task API queue, IAM producers, verified workload identity and read-only validation inventory. Does not activate admission."

  validation {
    condition     = var.task_api_runtime_bindings.validation_table_name == "" || can(regex("^[A-Za-z0-9_.-]{3,255}$", var.task_api_runtime_bindings.validation_table_name))
    error_message = "Task validation inventory requires one existing DynamoDB table name in this deployment account and region, or an empty binding."
  }

  validation {
    condition     = alltrue([for digest in var.task_api_runtime_bindings.worker_image_digests : can(regex("^sha256:[0-9a-f]{64}$", digest))])
    error_message = "Task worker identities must be immutable sha256 image digests."
  }
  validation {
    condition     = alltrue([for arn in concat(tolist(var.task_api_runtime_bindings.admission_producer_roles), tolist(var.task_api_runtime_bindings.dispatch_producer_roles), tolist(var.task_api_runtime_bindings.recovery_producer_roles)) : can(regex("^arn:[a-z0-9-]+:iam::[0-9]{12}:role/.+$", arn)) && !strcontains(arn, "*")])
    error_message = "Task producer bindings require IAM role ARNs, not sessions or wildcard principals."
  }
}

locals {
  task_api_config = merge(
    { for flag, enabled in var.task_api_flags : "task-api-${flag}-enabled" => tostring(enabled) },
    {
      "task-artifact-bucket-name"     = var.task_api_artifact_bucket_name
      "task-api-queue-url"            = var.task_api_runtime_bindings.queue_url
      "task-admission-producer-roles" = join(",", sort(tolist(var.task_api_runtime_bindings.admission_producer_roles)))
      "task-dispatch-producer-roles"  = join(",", sort(tolist(var.task_api_runtime_bindings.dispatch_producer_roles)))
      "task-recovery-producer-roles"  = join(",", sort(tolist(var.task_api_runtime_bindings.recovery_producer_roles)))
      "task-qualification-id"         = var.task_api_runtime_bindings.qualification_id
      "task-worker-image-digests"     = length(var.task_api_runtime_bindings.worker_image_digests) > 0 ? join(",", sort(tolist(var.task_api_runtime_bindings.worker_image_digests))) : "disabled"
      "task-worker-service-account"   = var.task_api_runtime_bindings.worker_service_account
      "task-validation-table-name"    = var.task_api_runtime_bindings.validation_table_name
    }
  )
}

resource "aws_ssm_parameter" "task_api_config" {
  for_each = var.task_api_prerequisites_enabled ? { for key, value in local.task_api_config : key => value if value != "" } : {}
  name     = "/adp/${var.environment}/gateway/${each.key}"
  type     = "String"
  value    = each.value
}
