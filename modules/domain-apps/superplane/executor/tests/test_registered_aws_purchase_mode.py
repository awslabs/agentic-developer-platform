"""On-Demand keeps the registered path only for its exact sealed native mode."""

import json
from types import SimpleNamespace

import pytest
from superplane_contracts.registered_request import is_registered_aws_request
from superplane_executor.registered_target import is_registered_request


def parameters(spot=False):
    return {
        "provider": "aws",
        "registered_spot": "true" if spot else "false",
        "registered_execution_mode": "issue-agent",
        "registered_bootstrap": "skypilot-hybrid",
        "controller_plan": json.dumps(
            {
                "version": 4,
                "aws_native_placement": {"version": 1, "spot": spot},
            }
        ),
    }


@pytest.mark.parametrize("spot", [True, False])
def test_exact_native_purchase_mode_uses_registered_target(spot):
    value = parameters(spot)
    assert is_registered_aws_request(value)
    assert is_registered_request(SimpleNamespace(parameters=value))


@pytest.mark.parametrize(
    "change",
    [
        "unsealed",
        "string-false",
        "integer-zero",
        "mode-flip",
        "provider",
        "wrong-plan-version",
        "bool-plan-version",
        "wrong-native-version",
        "execution-mode",
        "bootstrap",
        "malformed",
        "list-mode",
    ],
)
def test_unsealed_or_changed_on_demand_request_is_not_registered(change):
    value = parameters()
    plan = json.loads(value["controller_plan"])
    if change == "unsealed":
        plan["aws_native_placement"].pop("spot")
    elif change == "string-false":
        plan["aws_native_placement"]["spot"] = "false"
    elif change == "integer-zero":
        plan["aws_native_placement"]["spot"] = 0
    elif change == "mode-flip":
        value["registered_spot"] = "true"
    elif change == "provider":
        value["provider"] = "nebius"
    elif change == "wrong-plan-version":
        plan["version"] = 3
    elif change == "bool-plan-version":
        plan["version"] = True
    elif change == "wrong-native-version":
        plan["aws_native_placement"]["version"] = True
    elif change == "execution-mode":
        value["registered_execution_mode"] = "worker"
    elif change == "bootstrap":
        value["registered_bootstrap"] = "other"
    elif change == "list-mode":
        value["registered_spot"] = []
    value["controller_plan"] = "not-json" if change == "malformed" else json.dumps(plan)
    assert not is_registered_aws_request(value)
    assert not is_registered_request(SimpleNamespace(parameters=value))


def test_legacy_spot_classification_remains_supported():
    assert is_registered_aws_request({"registered_spot": "true"})
    assert not is_registered_aws_request({"registered_spot": "false"})
