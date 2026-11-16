"""Accounting tooling must not receive the web session signing secret."""

import os
import subprocess
import sys
from pathlib import Path


def run(source):
    environment = {**os.environ, "BG_TOKEN_SECRET_KEY": "", "AWS_EC2_METADATA_DISABLED": "true"}
    return subprocess.run(
        [sys.executable, "-c", source], cwd=Path(__file__).resolve().parents[2], env=environment, text=True, capture_output=True, timeout=20
    )


def test_usage_service_and_accounting_cli_import_without_loading_http_auth():
    result = run("""
import importlib.util
import sys
from src.usage import UsageService
from src.agentauth.task_historical_usage import HistoricalTaskUsageWriter
spec = importlib.util.spec_from_file_location('accounting_cli', 'scripts/reconcile-task-model-accounting.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert 'src.auth.middleware' not in sys.modules
assert 'src.auth.token_manager' not in sys.modules
assert 'src.usage.routes' not in sys.modules
""")
    assert result.returncode == 0, result.stderr


def test_router_export_still_requires_native_auth_configuration():
    result = run("""
import src.usage
try:
    src.usage.router
except ValueError as error:
    assert 'BG_TOKEN_SECRET_KEY' in str(error)
else:
    raise AssertionError('HTTP router bypassed its native auth setup')
""")
    assert result.returncode == 0, result.stderr
