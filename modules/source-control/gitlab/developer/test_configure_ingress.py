import copy
import importlib.util
from pathlib import Path

import pytest


spec = importlib.util.spec_from_file_location("ingress", Path(__file__).with_name("configure-ingress.py"))
ingress = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ingress)


@pytest.fixture
def clients(monkeypatch):
    config = {"region": "us-east-1", "account_id": "123456789012", "environment": "dev",
              "webhook_function": "gitlab", "producer_role": "producer"}
    current = {"FunctionArn": "gitlab", "Role": "producer", "LastUpdateStatus": "Successful",
               "RevisionId": "one", "CodeSha256": "unchanged-code", "Runtime": "python3.12",
               "Environment": {"Variables": {"LEGACY_REGISTRY": "preserved"}}}
    writes = []

    class Client:
        def client(self, name):
            return self

        def get_caller_identity(self):
            return {"Account": config["account_id"], "Arn": "operator"}

        def get_function_configuration(self, **kwargs):
            return copy.deepcopy(current)

        def get_parameter(self, **kwargs):
            return {"Parameter": {"Value": "https://gateway.example/dev"}}

        def update_function_configuration(self, **kwargs):
            writes.append(kwargs)
            current["Environment"] = kwargs["Environment"]
            current["RevisionId"] = "two"

        def get_waiter(self, name):
            return self

        def wait(self, **kwargs):
            pass

    monkeypatch.setattr(ingress.boto3, "Session", lambda **kwargs: Client())
    monkeypatch.setattr(ingress.subprocess, "run", lambda *args, **kwargs: None)
    return config, current, writes


def test_plan_does_not_mutate_and_apply_preserves_code_and_legacy_registry(clients, tmp_path):
    config, current, writes = clients
    plan = tmp_path / "plan.json"
    assert ingress.run(config, plan) == {"planned": True, "changes": True}
    assert not writes
    assert ingress.run(config, plan, True)["verified"]
    assert set(writes[0]) == {"FunctionName", "RevisionId", "Environment"}
    assert writes[0]["RevisionId"] == "one"
    assert current["Environment"]["Variables"]["LEGACY_REGISTRY"] == "preserved"
    assert current["CodeSha256"] == "unchanged-code"


def test_plan_refuses_intervening_configuration_change(clients, tmp_path):
    config, current, writes = clients
    plan = tmp_path / "plan.json"
    ingress.run(config, plan)
    current["RevisionId"] = "intervening-update"
    with pytest.raises(RuntimeError, match="stale"):
        ingress.run(config, plan, True)
    assert not writes


def test_mixed_registry_cannot_downgrade_global_protected_mode():
    with pytest.raises(ValueError, match="downgrade"):
        ingress.desired_variables(
            {"ADP_GITLAB_MODEL_POLICY_ENABLED": "true"},
            "https://gateway.example/dev/internal/v1/agent",
        )
