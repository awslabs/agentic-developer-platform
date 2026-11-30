# Operator inputs retained privately across portable release upgrades.
# Image selection remains owned by the release deployment.
output "orchestration_tick_upgrade_hold" {
  description = "Recovery marker distinguishing an interrupted upgrade hold from an operator-disabled schedule."
  value       = var.orchestration_tick_upgrade_hold
}

output "release_configuration" {
  description = "Account-local deployment settings for subsequent release upgrades."
  sensitive   = true
  # A scoped runtime reconciliation must also retain its reviewed upgrade inputs.
  depends_on = [module.orchestration_tick]
  value = {
    # Retain historical indexes even after Auto Mode frontend-rule retirement.
    internal_alb_arn                             = var.internal_alb_arn
    alb_security_group_ids                       = var.alb_security_group_ids
    internal_plane_alb_arn                       = var.internal_plane_alb_arn
    internal_plane_alb_security_group_ids        = var.internal_plane_alb_security_group_ids
    orchestration_tick_schedule_enabled          = var.orchestration_tick_schedule_enabled
    agent_context_ingestion_queue_arn            = var.agent_context_ingestion_queue_arn
    cognito_custom_domain                        = var.cognito_custom_domain
    cost_center                                  = var.cost_center
    create_test_users                            = var.create_test_users
    crew_dashboard_edge                          = var.crew_dashboard_edge
    crew_dashboard_enabled                       = var.crew_dashboard_enabled
    crew_dashboard_hostname                      = var.crew_dashboard_hostname
    crew_dashboard_zone_id                       = var.crew_dashboard_zone_id
    enable_agent_context_sqs                     = var.enable_agent_context_sqs
    enable_api_gateway                           = var.enable_api_gateway
    enable_chat_logging                          = var.enable_chat_logging
    enable_github_auth_broker                    = var.enable_github_auth_broker
    enable_lambda_reserved_concurrency           = var.enable_lambda_reserved_concurrency
    enable_mantle_passthrough                    = var.enable_mantle_passthrough
    enable_task_api_route                        = var.enable_task_api_route
    enable_codex_validation_route                = var.enable_codex_validation_route
    codex_validation_lambda_invoke_arn           = var.codex_validation_lambda_invoke_arn
    feature_agent_control_enabled                = var.feature_agent_control_enabled
    feature_chat_enabled                         = var.feature_chat_enabled
    feature_assistant_ui_enabled                 = var.feature_assistant_ui_enabled
    github_auth_allow_open_signup                = var.github_auth_allow_open_signup
    github_auth_allowed_orgs                     = var.github_auth_allowed_orgs
    github_auth_allowlist_mode                   = var.github_auth_allowlist_mode
    github_user_access_enabled                   = var.github_user_access_enabled
    orchestration_agent_authority_enabled        = var.orchestration_agent_authority_enabled
    orchestration_product_story_dispatch_enabled = var.orchestration_product_story_dispatch_enabled
    orchestration_gitlab_flow_enabled            = var.orchestration_gitlab_flow_enabled
    orchestration_engine_enabled                 = var.orchestration_engine_enabled
    persona_model_mapping_enabled                = var.persona_model_mapping_enabled
    persona_model_probe_destination_enabled      = var.persona_model_probe_destination_enabled
    persona_model_probe_external_id              = var.persona_model_probe_external_id
    model_probe_enabled                          = var.model_probe_enabled
    model_probe_max_slots_per_cycle              = var.model_probe_max_slots_per_cycle
    model_probe_budget_usd_per_cycle             = var.model_probe_budget_usd_per_cycle
    model_probe_max_budget_usd_per_attempt       = var.model_probe_max_budget_usd_per_attempt
    model_probe_model_allowlist                  = var.model_probe_model_allowlist
    model_probe_evidence_ttl_hours               = var.model_probe_evidence_ttl_hours
    native_credentials_enabled                   = var.native_credentials_enabled
    product_profile_enabled                      = var.product_profile_enabled
    product_onboarding_enabled                   = var.product_onboarding_enabled
    model_root_bindings                          = var.model_root_bindings
    gitlab_automation_table                      = var.gitlab_automation_table
    gitlab_origin_dns                            = var.gitlab_origin_dns
    gitlab_origin_arn                            = var.gitlab_origin_arn
    chat_model_policy_posture                    = var.chat_model_policy_posture
    rds_allocated_storage                        = var.rds_allocated_storage
    rds_instance_class                           = var.rds_instance_class
    redis_node_type                              = var.redis_node_type
    task_api_artifact_bucket_name                = var.task_api_artifact_bucket_name
    task_api_flags                               = var.task_api_flags
    task_api_lambda_function_name                = var.task_api_lambda_function_name
    task_api_lambda_invoke_arn                   = var.task_api_lambda_invoke_arn
    task_api_prerequisites_enabled               = var.task_api_prerequisites_enabled
    task_api_runtime_bindings                    = var.task_api_runtime_bindings
  }
}
