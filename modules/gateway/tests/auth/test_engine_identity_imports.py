"""Engine identity imports must not initialize browser-session authentication."""

import os
import subprocess
import sys


def run(source, **values):
    env = {k: v for k, v in os.environ.items() if k not in {"BG_TOKEN_SECRET_KEY", "BG_ENVIRONMENT", "ENVIRONMENT"}}
    return subprocess.run([sys.executable, "-c", source], env={**env, **values}, capture_output=True, text=True, timeout=30)


def test_engine_gitlab_imports_without_browser_session_secret():
    result = run(
        """
import sys
from src.orchestration import tick_handler
from src.orchestration.gitlab_merge import observe_gitlab
from src.auth.gitlab_sso import _get_environment
assert 'src.auth.middleware' not in sys.modules
assert _get_environment() == 'stage'
""",
        ENVIRONMENT="stage",
    )
    assert result.returncode == 0, result.stderr


def test_http_middleware_still_requires_configured_session_secret():
    result = run("from src.auth import auth_middleware")
    assert result.returncode != 0
    assert "Secret key must be provided" in result.stderr


def test_gateway_environment_takes_precedence():
    result = run("from src.auth.gitlab_sso import _get_environment; assert _get_environment() == 'prod'", BG_ENVIRONMENT="prod", ENVIRONMENT="stage")
    assert result.returncode == 0, result.stderr
