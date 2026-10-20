"""Collect Product scenario names used by the deployment acceptance inventory."""


def pytest_configure(config):
    config.addinivalue_line("python_functions", "deploy_core_receipt")
    config.addinivalue_line("python_functions", "reject_false_green")
    config.addinivalue_line("python_functions", "rollout_recovery")
    config.addinivalue_line("python_functions", "automatic_release_handoff")
    config.addinivalue_line("python_functions", "api_product_lifecycle")
    config.addinivalue_line("python_functions", "api_denial_oracle")
    config.addinivalue_line("python_functions", "api_recovery_cleanup")
    config.addinivalue_line(
        "markers", "live_only: requires protected deployed Product fixtures"
    )
    config.addinivalue_line("python_functions", "live_browser_create")
    config.addinivalue_line("python_functions", "live_browser_conflict_denial")
    config.addinivalue_line("python_functions", "live_browser_evidence")
    config.addinivalue_line("python_functions", "live_scope_isolation")
    config.addinivalue_line("python_functions", "live_scope_denials")
    config.addinivalue_line("python_functions", "live_scope_history_cleanup")
    config.addinivalue_line("python_functions", "portfolio_many_to_many")
    config.addinivalue_line("python_functions", "portfolio_history")
    config.addinivalue_line("python_functions", "portfolio_denials")
    config.addinivalue_line("python_functions", "initiative_cross_product")
    config.addinivalue_line("python_functions", "contribution_versioning")
    config.addinivalue_line("python_functions", "contribution_optional_access")
    config.addinivalue_line("python_functions", "optional_portfolio_ui")
    config.addinivalue_line("python_functions", "initiative_selection_ui")
    config.addinivalue_line("python_functions", "catalog_ui_failure_states")
    config.addinivalue_line("python_functions", "live_catalog_membership")
    config.addinivalue_line("python_functions", "live_catalog_history_access")
    config.addinivalue_line("python_functions", "live_catalog_recovery")
