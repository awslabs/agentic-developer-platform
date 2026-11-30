# Operator inputs retained privately across portable release upgrades.
# Image selection remains owned by the release deployment.
output "release_configuration" {
  description = "Account-local deployment settings for subsequent release upgrades."
  sensitive   = true
  # Retain GitLab inputs when reconciling this optional runtime independently.
  depends_on = [aws_lambda_function.gitlab_webhook]
  value = {
    agent_authority_enabled                = var.agent_authority_enabled
    agent_authority_legacy_workers_drained = var.agent_authority_legacy_workers_drained
    agent_authority_prepared               = var.agent_authority_prepared
    agent_authority_runtime_ready          = var.agent_authority_runtime_ready
    agent_authority_worker_image_digests   = var.agent_authority_worker_image_digests
    agent_control_enabled                  = var.agent_control_enabled
    agent_explanations_enabled             = var.agent_explanations_enabled
    agent_legacy_worker_admin_retired      = var.agent_legacy_worker_admin_retired
    agent_pod_deadline_seconds             = var.agent_pod_deadline_seconds
    agent_task_source_isolation_confirmed  = var.agent_task_source_isolation_confirmed
    agent_worker_admission_paused          = var.agent_worker_admission_paused
    agent_worker_memory_limit              = var.agent_worker_memory_limit
    agent_worker_memory_request            = var.agent_worker_memory_request
    codex_github_personas                  = var.codex_github_personas
    codex_reviewer_model                   = var.codex_reviewer_model
    codex_task_personas                    = var.codex_task_personas
    codex_validation_service_endpoint      = var.codex_validation_service_endpoint
    engine_operations_executor_enabled     = var.engine_operations_executor_enabled
    enable_adversarial_e2e                 = var.enable_adversarial_e2e
    enable_agent_otel                      = var.enable_agent_otel
    enable_lambda_reserved_concurrency     = var.enable_lambda_reserved_concurrency
    eventbridge_security_agent_org         = var.eventbridge_security_agent_org
    eventbridge_security_agent_repo        = var.eventbridge_security_agent_repo
    gateway_api_url                        = var.gateway_api_url
    gateway_authority_managed_policies     = var.gateway_authority_managed_policies
    internal_api_key_parameter_name        = var.internal_api_key_parameter_name
    internal_human_tasks_enabled           = var.internal_human_tasks_enabled
    internal_human_tasks_admission_ready   = var.internal_human_tasks_admission_ready
    internal_task_artifact_bucket_name     = var.internal_task_artifact_bucket_name
    persona_model_mapping_enabled          = var.persona_model_mapping_enabled
    persona_model_probe_enabled            = var.persona_model_probe_enabled
    persona_model_probe_schedule           = var.persona_model_probe_schedule
    persona_model_probe_deadline_seconds   = var.persona_model_probe_deadline_seconds
    shared_run_reporting_enabled           = var.shared_run_reporting_enabled
    shared_worker_continuation_enabled     = var.shared_worker_continuation_enabled
    task_api_admission_enabled             = var.task_api_admission_enabled
    task_api_human_enabled                 = var.task_api_human_enabled
    task_api_recovery_enabled              = var.task_api_recovery_enabled
    task_api_worker_enabled                = var.task_api_worker_enabled
    task_persona_tools                     = var.task_persona_tools
    task_tool_invoke_resources             = var.task_tool_invoke_resources
    gitlab_automation_table                = var.gitlab_automation_table
    gitlab_automation_instance             = var.gitlab_automation_instance
    gitlab_webhook_enabled                 = var.gitlab_webhook_enabled
    gitlab_legacy_webhook_secret_enabled   = var.gitlab_legacy_webhook_secret_enabled
    gitlab_model_policy_enabled            = var.gitlab_model_policy_enabled
    gitlab_project_registry_enabled        = var.gitlab_project_registry_enabled
  }
}
