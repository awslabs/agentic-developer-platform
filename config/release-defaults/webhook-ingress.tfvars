# Portable webhook settings. Runtime URLs, identities and images are discovered
# from the selected account by the deployment scripts, not copied from dev.
enable_lambda_reserved_concurrency = false
enable_agent_otel                  = true
persona_model_mapping_enabled      = true
# The full gateway exceeds IAM's aggregate inline-policy limit with these grants.
# Use the existing equivalent managed policies on portable installations.
gateway_authority_managed_policies = true
# The full installer prepares and verifies internal human Tasks before admission.
# Public Task ingress, owner enrollment and budgets remain independent.
internal_human_tasks_enabled = true
persona_model_probe_enabled  = true
persona_model_probe_schedule = "17 3 * * *"

# Full startup prepares signed authority before admitting work. Listener control
# stays independent of gateway visibility; explicit false survives upgrades.
agent_control_enabled = true
