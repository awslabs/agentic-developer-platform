import importlib.util
from pathlib import Path

import pytest

path = Path(__file__).resolve().parents[1] / "deployment_scope.py"
spec = importlib.util.spec_from_file_location("gitlab_deployment_scope_test", path)
scope = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scope)

ACCOUNT = "123456789012"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/adp-dev-gitlab-trusted-deployment"


def binding():
    name = f"adp-gitlab-deploy-dev-{ACCOUNT}"
    config = {"deployment_scope": "account", "github_environment": name}
    env = {"DEPLOYMENT_SCOPE": "account", "SELECTED_GITHUB_ENVIRONMENT": name,
           "SELECTED_ROLE_ARN": ROLE, "SELECTED_REGION": "us-east-1"}
    return config, env


def test_old_local_legacy_config_remains_compatible():
    assert scope.validate({}, {}, ACCOUNT, "dev", "us-east-1", ROLE) == ("legacy", "adp-gitlab-deploy-dev")


def test_account_mode_binds_selected_workflow_target():
    config, env = binding()
    assert scope.validate(config, env, ACCOUNT, "dev", "us-east-1", ROLE) == ("account", config["github_environment"])


@pytest.mark.parametrize("key,value", [("DEPLOYMENT_SCOPE", "legacy"), ("SELECTED_GITHUB_ENVIRONMENT", "adp-gitlab-deploy-dev"),
                                      ("SELECTED_ROLE_ARN", ROLE.replace(ACCOUNT, "999999999999")), ("SELECTED_REGION", "us-west-2")])
def test_runtime_target_drift_rejected(key, value):
    config, env = binding()
    env[key] = value
    with pytest.raises(ValueError):
        scope.validate(config, env, ACCOUNT, "dev", "us-east-1", ROLE)


@pytest.mark.parametrize("config", [{"deployment_scope": "account"}, {"github_environment": "free-name"},
                                    {"deployment_scope": "free-name", "github_environment": "free-name"}])
def test_no_partial_or_free_environment_override(config):
    with pytest.raises(ValueError):
        scope.target(config, ACCOUNT, "dev", ROLE)


def test_account_mode_cannot_omit_actual_workflow_selection():
    config, _ = binding()
    with pytest.raises(ValueError):
        scope.validate(config, {}, ACCOUNT, "dev", "us-east-1", ROLE)
