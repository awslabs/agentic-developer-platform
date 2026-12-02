# Portable gateway defaults; no platform-account identities or activation receipts.
cost_center                        = "engineering"
rds_instance_class                 = "db.t3.medium"
rds_allocated_storage              = 20
redis_node_type                    = "cache.t3.micro"
cognito_custom_domain              = ""
enable_api_gateway                 = true
create_test_users                  = false
enable_github_auth_broker          = true
github_auth_allowlist_mode         = "platform"
github_auth_allow_open_signup      = false
github_auth_allowed_orgs           = ""
enable_chat_logging                = true
enable_agent_context_sqs           = false
agent_context_ingestion_queue_arn  = ""
enable_mantle_passthrough          = true
enable_lambda_reserved_concurrency = false
persona_model_mapping_enabled      = true
# The full installer prepares internal human Task storage and runtime bindings,
# then opens admission after local readiness. Never copy another account's proof.
# One bounded daily proof for the seeded supervisor; no broad catalogue sweep.
# Existing explicit disabled controls and budgets win on portable upgrades.
model_probe_enabled                    = true
model_probe_max_slots_per_cycle        = 1
model_probe_budget_usd_per_cycle       = "0.30"
model_probe_max_budget_usd_per_attempt = "0.30"
model_probe_evidence_ttl_hours         = 48
model_probe_model_allowlist            = ["global.anthropic.claude-opus-5-5"]

# Signed, owner-authorized live controls; retained explicit false stays off.
feature_agent_control_enabled = true
