# Publish one Terraform-owned configuration source consumed directly by the
# gateway pod in every deployment path, including deploy-all.sh. No per-account
# SSM edits or kubectl set-env commands are required for authority configuration.
locals {
  worker_gateway_config = merge({
    AGENT_AUTHORITY_ENABLED                = tostring(var.agent_authority_enabled)
    ADP_ENGINE_OPERATIONS_EXECUTOR         = tostring(var.engine_operations_executor_enabled)
    ADP_SHARED_RUN_REPORTING_ENABLED       = tostring(var.shared_run_reporting_enabled)
    ADP_SHARED_WORKER_CONTINUATION_ENABLED = tostring(var.shared_worker_continuation_enabled)
    AGENT_WORKER_ROLE_ARN                  = aws_iam_role.agent_scaledjob.arn
    PERSONA_MODEL_MAPPING_ENABLED          = tostring(var.persona_model_mapping_enabled)
    ADP_CODEX_GITHUB_PERSONAS              = join(",", sort(tolist(var.codex_github_personas)))
    PERSONA_MODEL_PRODUCER_ROLES           = join(",", distinct(concat([aws_iam_role.lambda_execution.arn, "arn:aws:iam::${local.account_id}:role/adp-${var.environment}-agent-gateway-ingest"], var.persona_model_additional_producer_roles)))
    ADP_RUN_TASKS_ENABLED                  = tostring(var.agent_authority_enabled)
    ADP_DOOR_SERVICE_URL                   = var.agent_door_service_url
    AGENT_RUN_LOGS_BUCKET                  = aws_s3_bucket.agent_run_logs.bucket
    AGENT_FALLBACK_BUCKET                  = aws_s3_bucket.agent_run_logs.bucket
    ADP_WORK_CLAIMS_ENABLED                = tostring(var.agent_authority_enabled)
    ADP_WORK_CLAIM_PRODUCER_ROLES          = aws_iam_role.lambda_execution.arn
    ADP_TASK_MAX_USD_PER_TASK              = tostring(var.task_max_usd_per_task)
    ADP_TASK_PERSONA_TOOLS                 = jsonencode(merge(var.task_persona_tools, local.domain_worker_task_persona_tools))
    ADP_TASK_API_ADMISSION_ENABLED         = tostring(var.task_api_admission_enabled || var.internal_human_tasks_admission_ready)
    # Human authority also protects ongoing Task model/tool operations. Keep it
    # available while a canonical upgrade closes only new admission and drains.
    ADP_TASK_API_HUMAN_ENABLED            = tostring(var.task_api_human_enabled || (var.internal_human_tasks_enabled && var.task_api_worker_enabled && var.internal_task_artifact_bucket_name != ""))
    ADP_TASK_API_RECOVERY_ENABLED         = tostring(var.task_api_recovery_enabled)
    ADP_TASK_DISPATCH_PRODUCER_ROLES      = aws_iam_role.lambda_execution.arn
    ADP_TASK_RECOVERY_PRODUCER_ROLES      = aws_iam_role.lambda_execution.arn
    AGENT_WORKER_IMAGE_DIGESTS            = join(",", sort(tolist(var.agent_authority_worker_image_digests)))
    AGENT_WORKER_AUDIT_LOG_GROUP          = "/aws/eks/${local.eks_cluster_name}/cluster"
    AGENT_CONTROL_ENVELOPE_KEY_ID         = local.agent_authority_key_id
    AGENT_TASK_SOURCE_ROLE_ARN            = aws_iam_role.agent_scaledjob.arn
    AGENT_TASK_SOURCE_EKS_CLUSTER         = local.eks_cluster_name
    AGENT_TASK_SOURCE_ISOLATION_CONFIRMED = tostring(var.agent_task_source_isolation_confirmed)
    }, var.agent_authority_enabled ? {
    AGENT_AUTHORITY_TABLE    = aws_dynamodb_table.agent_authority.name
    WEBHOOK_EVENTS_TABLE     = aws_dynamodb_table.webhook_events.name
    AGENT_DISPATCH_QUEUE_URL = aws_sqs_queue.agent_submit.url
    ADP_RUN_TASK_QUEUE_URL   = aws_sqs_queue.agent_submit.url
    } : {}, var.agent_authority_enabled && var.task_api_worker_enabled ? {
    # Task delivery has its own workload verifier. Both verifiers must admit
    # the same protected pod when the ordinary worker changes identity.
    ADP_TASK_WORKER_SERVICE_ACCOUNT = local.agent_worker_sa_name
    ADP_TASK_WORKER_IMAGE_DIGESTS   = join(",", sort(tolist(var.agent_authority_worker_image_digests)))
    } : {}, var.internal_task_artifact_bucket_name != "" ? {
    # SSM retains these same bindings for the normal gateway/CI renderer. This
    # directly consumed owner avoids a stale rendered ConfigMap during startup.
    ADP_TASK_API_READ_ENABLED   = "true"
    ADP_TASK_API_WORKER_ENABLED = tostring(var.task_api_worker_enabled)
    ADP_TASK_API_QUEUE_URL      = aws_sqs_queue.agent_submit.url
    TASK_ARTIFACT_BUCKET_NAME   = var.internal_task_artifact_bucket_name
    } : {}, length(var.codex_task_personas) > 0 ? {
    ADP_CODEX_PERSONA_CATALOG_FILE = "/app/src/agentauth/codex-task-catalogue.json"
    } : {}, local.domain_operation_enabled ? {
    ADP_DOMAIN_OPERATION_BINDINGS = jsonencode(local.domain_operation_gateway_bindings)
  } : {}, var.domain_provider_authority == null ? {} : module.superplane_provider_authority[0].gateway_environment)
}

resource "kubernetes_config_map" "worker_gateway" {
  count = local.agent_authority_provisioned || var.shared_run_reporting_enabled ? 1 : 0
  metadata {
    name      = "adp-worker-authority-config"
    namespace = var.gateway_namespace
  }
  data       = local.worker_gateway_config
  depends_on = [module.superplane_operation_authority]
  lifecycle {
    precondition {
      condition = !var.internal_human_tasks_admission_ready || (
        var.internal_human_tasks_enabled && var.task_api_worker_enabled && var.task_api_recovery_enabled &&
        var.agent_authority_enabled && var.agent_authority_runtime_ready && !var.agent_worker_admission_paused &&
        var.internal_task_artifact_bucket_name != "" && length(var.agent_authority_worker_image_digests) > 0
      )
      error_message = "Internal human Task admission requires the installer-verified runtime, artifacts and unpaused protected consumers."
    }
    precondition {
      condition     = !var.shared_worker_continuation_enabled || (var.shared_run_reporting_enabled && !var.agent_authority_enabled)
      error_message = "Shared worker continuation requires verified shared reporting with protected authority disabled."
    }
  }
}

resource "terraform_data" "worker_gateway_rollout" {
  count = local.agent_authority_provisioned || var.shared_run_reporting_enabled ? 1 : 0
  triggers_replace = {
    configuration  = sha256(jsonencode(local.worker_gateway_config))
    marker_version = var.agent_authority_enabled ? data.aws_secretsmanager_secret_version.worker_marker[0].version_id : "disabled"
    rollout_script = filesha256("${path.module}/../scripts/rollout-worker-gateway.sh")
  }
  provisioner "local-exec" {
    command = "bash \"${path.module}/../scripts/rollout-worker-gateway.sh\""
    environment = {
      ADP_CLUSTER           = local.eks_cluster_name
      ADP_REGION            = var.aws_region
      ADP_NAMESPACE         = var.gateway_namespace
      ADP_AUTHORITY_ENABLED = tostring(var.agent_authority_enabled)
    }
  }
  depends_on = [
    kubernetes_config_map.worker_gateway,
    kubernetes_secret.agent_authority,
    kubernetes_secret.worker_run_services,
    aws_iam_role_policy.gateway_authorized_dispatch,
    aws_iam_role_policy_attachment.gateway_authorized_dispatch,
    aws_iam_role_policy.gateway_task_storage,
    aws_iam_role_policy_attachment.gateway_task_storage,
    kubernetes_cluster_role_binding.gateway_agent_tokenreview,
    kubernetes_role_binding.gateway_agent_pod_read,
    terraform_data.worker_security_rollout,
    module.superplane_operation_authority,
  ]
}

# The gateway-owned tick is planned before this module on fresh installations.
# A path lookup lets its first pass see no wiring; the normal second pass can
# consume these non-secret facts once webhook infrastructure exists.
resource "aws_ssm_parameter" "worker_runtime_wiring" {
  name = "/adp/${var.environment}/webhook-ingress/worker-runtime/wiring"
  type = "String"
  value = jsonencode({
    webhook_events_table               = aws_dynamodb_table.webhook_events.name
    webhook_events_kms_key_arn         = aws_kms_key.dynamodb.arn
    dispatch_queue_arn                 = aws_sqs_queue.agent_submit.arn
    dispatch_queue_url                 = aws_sqs_queue.agent_submit.url
    shared_worker_role_arn             = aws_iam_role.agent_scaledjob.arn
    run_report_key_parameter           = aws_ssm_parameter.agent_run_reporting_key.name
    engine_operations_executor_enabled = var.engine_operations_executor_enabled
    shared_run_reporting_enabled       = var.shared_run_reporting_enabled
    shared_worker_continuation_enabled = var.shared_worker_continuation_enabled
  })
}

variable "operations_max_turns" {
  description = "Maximum Claude Code turns for one operations story run (ADP_OPERATIONS_MAX_TURNS on the worker). Bounded 1-999 by operations-story-entry.ts; the run still ends earlier on a verified report or a budget stop."
  type        = number
  default     = 150
  validation {
    condition     = var.operations_max_turns >= 1 && var.operations_max_turns <= 999 && floor(var.operations_max_turns) == var.operations_max_turns
    error_message = "operations_max_turns must be an integer between 1 and 999."
  }
}

variable "engine_operations_executor_enabled" {
  description = "Enable operations executors on the gateway, scheduled engine and new workers. Accepted node policy, release pins and deployment gates remain required."
  type        = bool
  default     = false
  validation {
    condition     = !var.engine_operations_executor_enabled || (var.agent_authority_enabled && var.shared_run_reporting_enabled)
    error_message = "Operations execution requires protected authority and authenticated run reporting."
  }
}

variable "shared_run_reporting_enabled" {
  description = "Enable scoped engine reports only after migration, gateway and worker images plus signing material are verified."
  type        = bool
  default     = false
}

variable "shared_worker_continuation_enabled" {
  description = "Allow explicitly accepted shared-role continuation after reporting and model admission are verified."
  type        = bool
  default     = false
}

variable "codex_github_personas" {
  description = "Opt in to shared GitHub Codex Product, PM and Intent Refinement after matching worker, gateway and model evidence are deployed. These require agent_authority_enabled=true and agent_control_enabled=true. Architect is accepted for legacy configuration compatibility; native developer/reviewer/architect selection is independent."
  type        = set(string)
  default     = []
  validation {
    condition = alltrue([for persona in var.codex_github_personas : contains([
      "agent-codex-architect", "agent-codex-product", "agent-codex-pm", "agent-codex-intent-refinement"
    ], persona)])
    error_message = "Only shared GitHub report personas or the legacy native Architect selector may be enabled."
  }
}
