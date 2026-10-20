"""Collect the stable Product scenario selectors alongside ordinary pytest tests."""

import pytest


@pytest.fixture(autouse=True)
def product_profile_enabled(monkeypatch):
    monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "true")


def pytest_configure(config):
    for name in (
        "minimal_create_replay",
        "ui_minimal_save",
        "ui_shared_edit",
        "ui_input_recovery",
        "invalid_create_atomic",
        "read_scope_denial",
        "edit_race",
        "archive_and_history",
        "lost_response_replay",
        "cli_install_and_create",
        "cli_errors",
        "cli_retry_compatibility",
        "bind_close_history",
        "binding_constraints",
        "shared_team_permissions",
        "changefeed_immutable_refs",
        "changefeed_replay_retention",
        "changefeed_current_access",
        "scope_switch",
        "scope_drafts_and_links",
        "scope_admin_states",
        "session_minimal_resume",
        "progress_applicability",
        "session_state_freshness",
        "financial_roundtrip",
        "financial_validation",
        "financial_scope_provenance",
    ):
        config.addinivalue_line("python_functions", name)
