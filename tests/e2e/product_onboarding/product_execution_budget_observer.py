"""Observe execution funding separately from proposed Product financial values.

These existing APIs report Project limits and metered AI usage. They do not
claim coverage of external finance approvals, business actuals or FX systems.
"""

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from tests.e2e.product_onboarding.product_v06_live import api_json


def observe_execution_budget(provider, fixture, record):
    root = provider.base_url + "/api/v1"
    budget_path = "/projects/" + quote(fixture["project_id"], safe="") + "/budget"
    spend_path = "/products/" + quote(fixture["product_id"], safe="") + "/spend"
    budget = api_json(provider.request, fixture["observer"], "get", root + budget_path)
    spend = api_json(provider.request, fixture["observer"], "get", root + spend_path)
    budget_fields = {"product_id", "project_id", "period", "currency", "budget_usd", "spent_usd",
                     "reserved_usd", "available_usd", "accounting_status", "flows", "cost_scope",
                     "historical_attribution"}
    if (not isinstance(budget, dict) or not budget_fields <= budget.keys()
            or any(budget[key] != fixture[key] for key in ("product_id", "project_id"))
            or budget["period"] != "total" or budget["currency"] != "USD"
            or budget["accounting_status"] != "current"
            or budget["cost_scope"] != "metered_ai_usage"
            or budget["historical_attribution"] != "captured_at_execution"
            or not isinstance(budget["flows"], list)
            or not isinstance(spend, dict)
            or not {"product_id", "spent_usd", "projects", "cost_scope"} <= spend.keys()
            or spend["product_id"] != fixture["product_id"]
            or spend["cost_scope"] != "metered_ai_usage"
            or not isinstance(spend["projects"], list)):
        raise AssertionError("Execution budget observation is unavailable, incomplete or outside the owned scope")
    observed = deepcopy({"budget": {key: budget[key] for key in sorted(budget_fields)}, "spend": spend})
    # CaseEvidence normally records Product routes only; retain this independent
    # Project budget response as well, without credentials or request headers.
    if len(record.reads) > 48:
        raise ValueError("Product API evidence exceeds its bound")
    record.reads.extend([{"surface": "project_execution_budget", "status": 200, "body": deepcopy(budget)},
                         {"surface": "product_metered_spend", "status": 200, "body": deepcopy(spend)}])
    return observed


def assert_unfunded_execution_budget(observed):
    """An owned proposed-plan fixture must have no execution funding or usage."""
    budget, spend = observed["budget"], observed["spend"]
    if budget["budget_usd"] is not None or budget["available_usd"] is not None:
        raise AssertionError("Proposed financial fixture has an execution spending limit")
    values = (budget["spent_usd"], budget["reserved_usd"], spend["spent_usd"])
    try:
        if any(type(value) not in (str, int, float) or not Decimal(str(value)).is_finite()
               or Decimal(str(value)) != 0 for value in values):
            raise ValueError
    except (ValueError, InvalidOperation):
        raise AssertionError("Proposed financial fixture has unknown or nonzero metered execution spend") from None
    if budget["flows"] or spend["projects"]:
        raise AssertionError("Proposed financial fixture has attributed execution usage")
