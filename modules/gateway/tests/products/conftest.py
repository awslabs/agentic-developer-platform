"""Collect the stable Product scenario selectors alongside ordinary pytest tests."""


def pytest_configure(config):
    for name in (
        "minimal_create_replay",
        "invalid_create_atomic",
        "read_scope_denial",
        "edit_race",
        "archive_and_history",
        "lost_response_replay",
        "cli_install_and_create",
        "cli_errors",
        "cli_retry_compatibility",
    ):
        config.addinivalue_line("python_functions", name)
