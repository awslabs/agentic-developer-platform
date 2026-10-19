"""Collect the stable Product scenario selectors alongside ordinary pytest tests."""


def pytest_configure(config):
    for name in ("minimal_create_replay", "invalid_create_atomic", "read_scope_denial"):
        config.addinivalue_line("python_functions", name)
