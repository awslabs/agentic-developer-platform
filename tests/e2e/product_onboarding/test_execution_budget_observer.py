"""Independent execution funding reads reject missing, foreign or invented data."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding.product_execution_budget_observer import (
    assert_unfunded_execution_budget, observe_execution_budget,
)


@pytest.fixture
def observed_accounts():
    budget = {"product_id": "product-1", "project_id": "project-1", "period": "total", "currency": "USD",
              "budget_usd": None, "spent_usd": "0", "reserved_usd": "0", "available_usd": None,
              "accounting_status": "current", "flows": [], "cost_scope": "metered_ai_usage",
              "historical_attribution": "captured_at_execution"}
    spend = {"product_id": "product-1", "spent_usd": "0", "projects": [], "cost_scope": "metered_ai_usage"}
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status=200, headers={}, json=lambda: deepcopy(budget if url.endswith("/budget") else spend))

    provider = SimpleNamespace(base_url="https://example.test", request=SimpleNamespace(get=get))
    fixture = {"product_id": "product-1", "project_id": "project-1", "observer": {"access_token": "observer-test-token"}}
    record = SimpleNamespace(reads=[])
    return provider, fixture, record, budget, spend, calls


def test_observes_existing_budget_and_spend_apis_with_observer_identity(observed_accounts):
    provider, fixture, record, budget, spend, calls = observed_accounts
    result = observe_execution_budget(provider, fixture, record)
    assert result == {"budget": budget, "spend": spend}
    assert_unfunded_execution_budget(result)
    assert [url for url, _ in calls] == ["https://example.test/api/v1/projects/project-1/budget",
                                        "https://example.test/api/v1/products/product-1/spend"]
    assert all(options["headers"]["Authorization"] == "Bearer observer-test-token" for _, options in calls)
    assert [entry["surface"] for entry in record.reads] == ["project_execution_budget", "product_metered_spend"]
    budget["budget_usd"] = "75.00"
    assert result["budget"]["budget_usd"] is None and record.reads[0]["body"]["budget_usd"] is None


@pytest.mark.parametrize("fault", ["product", "project", "spend_scope", "incomplete", "pending", "unavailable",
                                  "currency", "budget_cost_scope", "spend_cost_scope", "attribution", "missing_spend"])
def test_unknown_or_foreign_observations_are_never_treated_as_no_effects(observed_accounts, fault):
    provider, fixture, record, budget, spend, _ = observed_accounts
    if fault in ("product", "project"):
        budget[fault + "_id"] = "foreign"
    elif fault == "spend_scope":
        spend["product_id"] = "foreign"
    elif fault == "incomplete":
        del budget["budget_usd"]
    elif fault in ("pending", "unavailable"):
        budget["accounting_status"] = fault
    elif fault == "currency":
        budget["currency"] = "EUR"
    elif fault.endswith("cost_scope"):
        (budget if fault.startswith("budget") else spend)["cost_scope"] = "all_financial_actuals"
    elif fault == "attribution":
        budget["historical_attribution"] = "inferred"
    else:
        del spend["projects"]
    with pytest.raises(AssertionError, match="unavailable, incomplete or outside"):
        observe_execution_budget(provider, fixture, record)


@pytest.mark.parametrize("fault", ["limit", "available", "spent", "reserved", "product_spend", "flow",
                                  "project", "missing_amount", "nan", "boolean"])
def test_existing_execution_effects_cannot_be_claimed_as_a_proposed_plan(observed_accounts, fault):
    provider, fixture, record, budget, spend, _ = observed_accounts
    if fault in ("limit", "available", "spent", "reserved"):
        budget[{"limit": "budget_usd", "available": "available_usd", "spent": "spent_usd", "reserved": "reserved_usd"}[fault]] = "0.01"
    elif fault == "product_spend":
        spend["spent_usd"] = "0.01"
    elif fault == "flow":
        budget["flows"] = [{"flow_id": None, "spent_usd": "0", "run_count": 1}]
    elif fault == "project":
        spend["projects"] = [{"project_id": "project-1", "spent_usd": "0"}]
    else:
        budget["spent_usd"] = {"missing_amount": None, "nan": "NaN", "boolean": False}[fault]
    with pytest.raises(AssertionError, match="execution|metered"):
        assert_unfunded_execution_budget(observe_execution_budget(provider, fixture, record))
